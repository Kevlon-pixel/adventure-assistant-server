"""Темп запросов к открытым источникам.

У каждого источника одна очередь: запрос занимает в ней место и ждёт своего времени.
Очередь процессов фоновых задач лежит в базе, поэтому общий предел соблюдают все вместе.
"""

import asyncio
import time
from collections import defaultdict
from typing import Protocol

from sqlalchemy import Double, Interval, cast, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.types import SourceFailure
from app.models.area import SourceSlot

# Дольше этого запрос своей очереди не ждёт: источник попросил о большой паузе.
MAX_WAIT_S = 60.0


class SourceError(Exception):
    """Источник не дал данных. Сбой считается временным."""

    def __init__(self, failure: SourceFailure, message: str, retry_after_s: float | None = None) -> None:
        super().__init__(message)
        self.failure = failure
        self.retry_after_s = retry_after_s


def _too_long(source: str, wait_s: float) -> SourceError:
    return SourceError(SourceFailure.rate_limited, f"{source} is on hold for {wait_s:.0f}s", wait_s)


class Pacer(Protocol):
    async def wait(self, source: str, interval_s: float) -> None:
        """Ждёт очереди запроса; следующий пойдёт не раньше чем через `interval_s`."""

    async def hold(self, source: str, delay_s: float) -> None:
        """Источник попросил подождать: до конца паузы к нему не обращается никто."""


class LocalPacer:
    """Очередь внутри процесса — для сборки каталога из командной строки."""

    def __init__(self) -> None:
        self._next: dict[str, float] = defaultdict(float)

    async def wait(self, source: str, interval_s: float) -> None:
        now = time.monotonic()
        slot = max(now, self._next[source])
        if slot - now > MAX_WAIT_S:
            raise _too_long(source, slot - now)
        self._next[source] = slot + interval_s
        await asyncio.sleep(slot - now)

    async def hold(self, source: str, delay_s: float) -> None:
        self._next[source] = max(self._next[source], time.monotonic() + delay_s)


class DatabasePacer:
    """Очередь, общая для всех процессов."""

    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def wait(self, source: str, interval_s: float) -> None:
        # Часы базы: у процессов на разных машинах они могут расходиться.
        now = func.clock_timestamp()
        interval = _seconds(interval_s)
        wait_s = cast(func.extract("epoch", SourceSlot.next_at - interval - now), Double)
        reserve = (
            insert(SourceSlot)
            .values(source=source, next_at=now + interval)
            .on_conflict_do_update(
                index_elements=[SourceSlot.source],
                set_={"next_at": func.greatest(SourceSlot.next_at, now) + interval},
                where=SourceSlot.next_at <= now + _seconds(MAX_WAIT_S),
            )
            .returning(wait_s)
        )
        async with self._sessions() as session:
            delay_s = await session.scalar(reserve)
            await session.commit()
            if delay_s is None:
                left = cast(func.extract("epoch", SourceSlot.next_at - now), Double)
                held_s = await session.scalar(select(left).where(SourceSlot.source == source))
                raise _too_long(source, max(held_s or 0.0, 1.0))
        await asyncio.sleep(max(delay_s, 0.0))

    async def hold(self, source: str, delay_s: float) -> None:
        until = func.clock_timestamp() + _seconds(delay_s)
        statement = (
            insert(SourceSlot)
            .values(source=source, next_at=until)
            .on_conflict_do_update(
                index_elements=[SourceSlot.source],
                set_={"next_at": func.greatest(SourceSlot.next_at, until)},
            )
        )
        async with self._sessions() as session:
            await session.execute(statement)
            await session.commit()


def _seconds(value: float):
    return cast(func.make_interval(0, 0, 0, 0, 0, 0, value), Interval)
