"""Загрузка областей процессом фоновых задач.

Процесс берёт область из очереди в аренду и, пока работает, продлевает её. Если он пропал,
аренда истекает и область достаётся другому. Записать результат может только тот, у кого
аренда сейчас: проверка и запись мест — одна транзакция.
"""

import asyncio
import logging
import time
import uuid
from contextlib import suppress
from dataclasses import dataclass
from datetime import timedelta

from geoalchemy2.shape import to_shape
from sqlalchemy import ColumnElement, case, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.cache import invalidate_catalog
from app.core.config import Settings
from app.core.types import AreaStage, AreaStatus, SourceFailure
from app.models.area import Area
from app.services.areas import lock_queue
from app.services.catalog_import import save_area
from app.services.city_catalog import CityCatalog, collect_city
from app.services.pacing import SourceError
from app.services.sources import Sources

log = logging.getLogger("planner.areas")

# Сколько при остановке ждать базу, чтобы вернуть область в очередь. Не вышло — область достанется
# другому процессу, когда истечёт аренда.
_RELEASE_TIMEOUT_S = 10


class LeaseLostError(Exception):
    """Область уже загружает другой процесс."""


@dataclass(frozen=True)
class Job:
    area_id: uuid.UUID
    lease_token: uuid.UUID
    name: str
    lat: float
    lon: float
    radius_km: float
    is_expanded: bool
    # Сколько мест в области сейчас: больше нуля бывает только при обновлении.
    places_count: int
    attempt: int


def _unless_loaded(status: AreaStatus) -> ColumnElement[str]:
    """Новое состояние; уже загруженная область при любой неудаче остаётся готовой."""
    return case((Area.loaded_at.is_not(None), AreaStatus.ready), else_=status)


class AreaLoader:
    def __init__(
        self, sessions: async_sessionmaker[AsyncSession], sources: Sources, settings: Settings
    ) -> None:
        self._sessions = sessions
        self._sources = sources
        self._settings = settings

    async def load_waiting(self) -> None:
        """Загружает области, пока очередь не опустеет."""
        while await self.load_next():
            pass

    async def load_next(self) -> bool:
        """Загружает одну область. False — загружать нечего или общий предел уже занят."""
        job = await self.claim()
        if job is None:
            return False
        started = time.monotonic()
        log.info("area %s (%s): attempt %d", job.area_id, job.name, job.attempt)
        heartbeat = asyncio.create_task(self._keep_lease(job))
        try:
            await self._load(job)
            log.info("area %s: ready in %.1fs", job.area_id, time.monotonic() - started)
        except LeaseLostError:
            log.warning("area %s: lease lost, result dropped", job.area_id)
        except SourceError as exc:
            log.warning("area %s: %s", job.area_id, exc)
            await self._fail(job, exc.failure, exc.retry_after_s)
        except asyncio.CancelledError:
            # Процесс останавливают: область сразу достаётся следующему, попытка не в счёт.
            try:
                async with asyncio.timeout(_RELEASE_TIMEOUT_S):
                    await self._release(job)
            except Exception:
                # Ошибка не должна подменить отмену: процесс продолжил бы работу.
                log.exception("area %s: release failed", job.area_id)
            raise
        except Exception:
            # Непредвиденный ответ источника или ошибка в коде: повторы конечны, очередь не встанет.
            log.exception("area %s failed", job.area_id)
            await self._fail(job, SourceFailure.source_unavailable, None)
        finally:
            heartbeat.cancel()
            with suppress(asyncio.CancelledError):
                await heartbeat
        return True

    # --- Очередь ---

    async def claim(self) -> Job | None:
        """Берёт в аренду область, которой пора заняться: сначала новые, потом обновления."""
        now = func.now()
        async with self._sessions() as session:
            await lock_queue(session)
            active = await session.scalar(
                select(func.count()).select_from(Area).where(Area.lease_until > now)
            )
            if (active or 0) >= self._settings.area_max_parallel:
                return None
            waiting = (
                select(Area)
                .where(Area.next_attempt_at <= now, or_(Area.lease_until.is_(None), Area.lease_until <= now))
                .order_by(Area.loaded_at.is_not(None), Area.next_attempt_at)
                .limit(1)
                .with_for_update(skip_locked=True)
            )
            while (area := await session.scalar(waiting)) is not None:
                if area.attempts < self._settings.area_max_attempts:
                    break
                # Процесс каждый раз пропадал посреди загрузки, не успев сообщить о неудаче.
                log.error("area %s: given up after %d attempts", area.id, area.attempts)
                area.next_attempt_at = area.lease_until = area.lease_token = None
                if area.loaded_at is None:
                    area.status = AreaStatus.failed
                    area.error = area.error or SourceFailure.source_unavailable
                await session.flush()
            if area is None:
                await session.commit()
                return None
            area.lease_token = uuid.uuid4()
            area.lease_until = now + self._lease
            area.attempts += 1
            area.stage = AreaStage.places
            if area.loaded_at is None:
                area.status = AreaStatus.loading
            point = to_shape(area.location)
            job = Job(
                area_id=area.id,
                lease_token=area.lease_token,
                name=area.name,
                lat=point.y,
                lon=point.x,
                radius_km=area.radius_km,
                is_expanded=area.is_expanded,
                places_count=area.places_count,
                attempt=area.attempts,
            )
            await session.commit()
            return job

    @property
    def _lease(self) -> timedelta:
        return timedelta(seconds=self._settings.area_lease_s)

    async def _update(self, job: Job, **values) -> bool:
        """Меняет область, если аренда ещё наша."""
        async with self._sessions() as session:
            result = await session.execute(
                update(Area)
                .where(Area.id == job.area_id, Area.lease_token == job.lease_token)
                .values(**values)
                .execution_options(synchronize_session=False)
            )
            await session.commit()
        return result.rowcount == 1

    async def _keep_lease(self, job: Job) -> None:
        while True:
            await asyncio.sleep(self._settings.area_lease_s / 4)
            try:
                if not await self._update(job, lease_until=func.now() + self._lease):
                    return
            except Exception:
                # База недоступна: если она вернётся раньше, чем истечёт аренда, загрузка уцелеет.
                log.exception("area %s: lease renewal failed", job.area_id)
                # Сбой мог прийти вместо отмены: загрузка уже кончилась и ждёт конца продления.
                if asyncio.current_task().cancelling():
                    return

    async def _fail(self, job: Job, failure: SourceFailure, retry_after_s: float | None) -> None:
        settings = self._settings
        values = {"stage": None, "lease_token": None, "lease_until": None, "error": failure}
        final = job.attempt >= settings.area_max_attempts
        if final:
            values["next_attempt_at"] = None
        else:
            pause_s = min(settings.area_retry_base_s * 2 ** (job.attempt - 1), settings.area_retry_max_s)
            # Источник просил подождать дольше — ждём, сколько просил.
            pause_s = max(pause_s, retry_after_s or 0)
            values["next_attempt_at"] = func.now() + timedelta(seconds=pause_s)
        await self._update(
            job, **values, status=_unless_loaded(AreaStatus.failed if final else AreaStatus.pending)
        )

    async def _release(self, job: Job) -> None:
        await self._update(
            job,
            stage=None,
            lease_token=None,
            lease_until=None,
            attempts=job.attempt - 1,
            status=_unless_loaded(AreaStatus.pending),
        )

    # --- Загрузка ---

    async def _load(self, job: Job) -> None:
        radius_km, is_expanded = job.radius_km, job.is_expanded
        catalog = await self._collect(job, radius_km)
        if len(catalog.places) < self._settings.area_min_places and not is_expanded:
            radius_km, is_expanded = radius_km * 2, True
            catalog = await self._collect(job, radius_km)
        await self._set_stage(job, AreaStage.saving)
        await self._save(job, catalog, radius_km, is_expanded)
        await invalidate_catalog()

    async def _collect(self, job: Job, radius_km: float) -> CityCatalog:
        async def on_stage(stage: AreaStage) -> None:
            await self._set_stage(job, stage)

        catalog = await collect_city(self._sources, job.lat, job.lon, radius_km, on_stage)
        if job.places_count and not catalog.elements_count:
            # Город не мог исчезнуть целиком: это сбой источника, а не повод стереть места.
            raise SourceError(SourceFailure.source_unavailable, "overpass returned an empty area")
        return catalog

    async def _set_stage(self, job: Job, stage: AreaStage) -> None:
        if not await self._update(job, stage=stage, lease_until=func.now() + self._lease):
            raise LeaseLostError

    async def _save(self, job: Job, catalog: CityCatalog, radius_km: float, is_expanded: bool) -> None:
        async with self._sessions() as session:
            # Строка занята до конца записи: продлить или перехватить аренду в это время нельзя.
            area = await session.scalar(
                select(Area)
                .where(Area.id == job.area_id, Area.lease_token == job.lease_token)
                .with_for_update()
            )
            if area is None:
                raise LeaseLostError
            report = await save_area(
                session, area, job.lat, job.lon, radius_km, catalog.places, catalog.hotels
            )
            area.radius_km, area.is_expanded = radius_km, is_expanded
            area.status = AreaStatus.ready
            area.loaded_at = func.now()
            area.stage = area.error = area.next_attempt_at = area.lease_token = area.lease_until = None
            area.attempts = 0
            await session.commit()
        log.info("area %s: %s, hotels %d", job.area_id, report, len(catalog.hotels))
