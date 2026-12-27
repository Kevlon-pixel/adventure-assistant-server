"""Области: города, места которых собираются из открытых источников по запросу.

Здесь — запросы приложения: завести область, узнать её состояние, прочитать отели.
Сами места загружает процесс фоновых задач (`area_loader.py`), а очередь — это строки
таблицы, у которых назначено время следующей попытки.
"""

import math
import uuid
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta

from geoalchemy2 import Geometry
from geoalchemy2.shape import to_shape
from sqlalchemy import Row, cast, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.cache import get_cache
from app.core.config import get_settings
from app.core.errors import LimitedError, NotFoundError, OverloadedError, TooManyRequestsError
from app.core.types import AreaStatus
from app.models.area import Area, AreaHotel, Hotel
from app.schemas.area import AreaOut, AreaRequest, HotelOut, HotelPage
from app.services import destinations
from app.services.catalog_rules import DUPLICATE_DISTANCE_M, _is_readable, normalize_name
from app.services.geo import geog_point, haversine_m

# Ключ блокировки очереди: её держат те, кто ставит область в очередь и берёт из неё, —
# от проверки до записи.
QUEUE_LOCK = 760_002
RATE_WINDOW_S = 3600
# Через сколько предлагать повторить запрос, когда очередь заполнена.
QUEUE_RETRY_S = 60
# Точки ближе этого (около 100 м) с одним названием — одна область.
_POINT_DIGITS = 3


async def lock_queue(session: AsyncSession) -> None:
    await session.execute(select(func.pg_advisory_xact_lock(QUEUE_LOCK)))


async def request_area(session: AsyncSession, body: AreaRequest, client: str, limit: int) -> AreaOut:
    """Возвращает область, а если её нет — заводит и ставит в очередь. Неудавшуюся ставит снова,
    устаревшую — на обновление. `client` и `limit` — кто просит и сколько загрузок в час ему можно."""
    values = await _target(session, body)
    area = await _by_key(session, values["key"])
    if area is None or _needs_loading(area):
        await lock_queue(session)
        # Пока запрос ждал очереди, область мог завести или поставить в очередь другой.
        area = await _by_key(session, values["key"])
        if area is None or _needs_loading(area):
            area = await _enqueue(session, area, values, client, limit)
        await session.commit()
    return _out(area)


async def get_area(session: AsyncSession, area_id: uuid.UUID) -> AreaOut:
    return _out(await _area(session, area_id))


async def list_hotels(
    session: AsyncSession, area_id: uuid.UUID, q: str | None, limit: int, offset: int
) -> HotelPage:
    """Отели области, от ближайших к точке города; те, чьё название не прочесть, — в конце."""
    center = to_shape((await _area(session, area_id)).location)
    conditions = [Hotel.id.in_(select(AreaHotel.hotel_id).where(AreaHotel.area_id == area_id))]
    if q and q.strip():
        conditions.append(Hotel.name.icontains(q.strip(), autoescape=True))
    geometry = cast(Hotel.location, Geometry)
    rows = await session.execute(
        select(
            Hotel.id,
            Hotel.name,
            Hotel.kind,
            func.ST_Y(geometry).label("lat"),
            func.ST_X(geometry).label("lon"),
            Hotel.address,
            Hotel.stars,
        )
        .where(*conditions)
        .order_by(func.ST_Distance(Hotel.location, geog_point(center.y, center.x)), Hotel.name, Hotel.id)
    )
    # Страница вырезается здесь: письменность названия и повторы база не распознаёт, а отелей в
    # области — до пары тысяч коротких строк.
    hotels = sorted(_without_repeats(rows), key=lambda hotel: not _is_readable(hotel.name))
    page = hotels[offset : offset + limit]
    return HotelPage(items=[HotelOut.model_validate(row) for row in page], total=len(hotels))


def _without_repeats(rows: Iterable[Row]) -> list[Row]:
    """Один отель бывает отмечен в источнике дважды — точкой и зданием. Остаётся первый."""
    kept: dict[str, list[Row]] = {}
    unique = []
    for row in rows:
        same = kept.setdefault(normalize_name(row.name) or row.name, [])
        if all(haversine_m(row.lat, row.lon, o.lat, o.lon) > DUPLICATE_DISTANCE_M for o in same):
            same.append(row)
            unique.append(row)
    return unique


async def _target(session: AsyncSession, body: AreaRequest) -> dict:
    """Поля новой области. Круг направления — тот же, что показывает справочник."""
    if body.destination_id is not None:
        found = await destinations.get(session, body.destination_id)
        key, name, lat, lon, radius_km = (
            f"destination:{found.id}",
            found.name,
            found.lat,
            found.lon,
            found.radius_km,
        )
    else:
        # Центр округлён, чтобы область не зависела от того, кто из соседей выбрал её первым.
        # Сложение с нулём убирает «-0.0», а меридианы -180 и 180 — один и тот же.
        lat, lon = round(body.lat, _POINT_DIGITS) + 0.0, round(body.lon, _POINT_DIGITS) + 0.0
        lon = 180.0 if lon == -180 else lon
        name, radius_km = body.name, destinations.radius_km(None)
        # Название входит в ключ: иначе всем показывалось бы то, что ввёл первый.
        key = f"point:{lat},{lon}:{destinations.search_key(name)}"
    return {
        "key": key,
        "destination_id": body.destination_id,
        "name": name,
        "location": f"SRID=4326;POINT({lon} {lat})",
        "radius_km": radius_km,
    }


async def _by_key(session: AsyncSession, key: str) -> Area | None:
    query = select(Area).where(Area.key == key).execution_options(populate_existing=True)
    return await session.scalar(query)


async def _area(session: AsyncSession, area_id: uuid.UUID) -> Area:
    area = await session.get(Area, area_id)
    if area is None:
        raise NotFoundError("Area not found")
    return area


def _needs_loading(area: Area) -> bool:
    if area.next_attempt_at is not None:
        return False
    if area.loaded_at is None:
        return True
    return datetime.now(UTC) - area.loaded_at > timedelta(days=get_settings().area_refresh_days)


async def _enqueue(session: AsyncSession, area: Area | None, values: dict, client: str, limit: int) -> Area:
    try:
        await _check_limits(session, client, limit)
    except LimitedError:
        # Готовая область и без обновления годится.
        if area is not None and area.loaded_at is not None:
            return area
        raise
    if area is None:
        area = Area(**values, status=AreaStatus.pending)
        session.add(area)
    elif area.loaded_at is None:
        area.status = AreaStatus.pending
    area.error = None
    area.attempts = 0
    # Часы базы: по ним же очередь решает, пора ли браться за область.
    area.next_attempt_at = func.now()
    await session.flush()
    # Место хранится строкой до перечитывания из базы, а ответу нужны координаты.
    await session.refresh(area)
    return area


async def _check_limits(session: AsyncSession, client: str, limit: int) -> None:
    waiting = await session.scalar(
        select(func.count()).select_from(Area).where(Area.next_attempt_at.is_not(None))
    )
    if (waiting or 0) >= get_settings().area_queue_max:
        raise OverloadedError("Too many cities are being loaded, try again later", QUEUE_RETRY_S)
    if limit > 0 and await get_cache().hit(f"rate:area:{client}", RATE_WINDOW_S) > limit:
        raise TooManyRequestsError("Too many new cities requested, try again later", RATE_WINDOW_S)


def _out(area: Area) -> AreaOut:
    point = to_shape(area.location)
    # Обновление готовой области и его неудачи приложению не видны: места остаются на месте.
    ready = area.status == AreaStatus.ready
    retry_after_s = None
    if area.status == AreaStatus.pending and area.error and area.next_attempt_at is not None:
        left = (area.next_attempt_at - datetime.now(UTC)).total_seconds()
        retry_after_s = max(0, math.ceil(left))
    return AreaOut(
        id=area.id,
        destination_id=area.destination_id,
        name=area.name,
        lat=point.y,
        lon=point.x,
        radius_km=area.radius_km,
        status=area.status,
        stage=area.stage if area.status == AreaStatus.loading else None,
        places_count=area.places_count,
        hotels_count=area.hotels_count,
        updated_at=area.loaded_at,
        retry_after_s=retry_after_s,
        error=None if ready else area.error,
    )
