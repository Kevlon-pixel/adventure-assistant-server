"""Каталог мест: чтение с кэшем и правка.

Общедоступные ответы кэшируются целиком; любая правка сбрасывает кэш сменой версии
(`invalidate_catalog`). Выдача с неопубликованными местами для модератора не кэшируется.
"""

import hashlib
import json
import math
import uuid
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from enum import StrEnum

from geoalchemy2 import Geography, Geometry
from geoalchemy2.shape import to_shape
from sqlalchemy import ColumnElement, and_, any_, cast, exists, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.cache import cached_catalog, invalidate_catalog
from app.core.errors import ConflictError, InvalidError, NotFoundError
from app.models.catalog import Category, Place
from app.models.trip import Trip, TripItem
from app.models.user import User
from app.schemas.catalog import (
    MAX_SORT_ORDER,
    CategoryCreate,
    CategoryOut,
    CategoryUpdate,
    CityOut,
    PlaceCreate,
    PlaceOut,
    PlacePage,
    PlaceUpdate,
    visit_minutes,
)
from app.services.geo import geog_point

# Категория убранных мест, чью категорию удалили.
_FALLBACK_CATEGORY = "sight"

# Рамка шире или выше этого, в градусах, сравнивается с координатами мест напрямую.
_WIDE_BBOX_DEG = 10


class PlaceSort(StrEnum):
    popularity = "popularity"
    distance = "distance"
    name = "name"


@dataclass(frozen=True)
class PlaceSearch:
    """Условия поиска по каталогу."""

    q: str | None = None
    categories: list[str] = field(default_factory=list)
    city: str | None = None
    lat: float | None = None
    lon: float | None = None
    radius_m: float | None = None
    # minLon, minLat, maxLon, maxLat
    bbox: tuple[float, float, float, float] | None = None
    sort: PlaceSort = PlaceSort.popularity
    limit: int = 50
    offset: int = 0

    @property
    def has_point(self) -> bool:
        return self.lat is not None and self.lon is not None

    def cache_suffix(self) -> str:
        raw = json.dumps(asdict(self), ensure_ascii=False, sort_keys=True)
        return "places:" + hashlib.sha256(raw.encode()).hexdigest()[:32]


# --- Категории ---


async def list_categories(session: AsyncSession) -> list[dict]:
    async def load() -> list[dict]:
        rows = await session.scalars(select(Category).order_by(Category.sort_order, Category.name))
        return [CategoryOut.model_validate(c).model_dump() for c in rows]

    return await cached_catalog("categories", load)


async def create_category(session: AsyncSession, body: CategoryCreate) -> Category:
    data = body.model_dump()
    if data["sort_order"] is None:
        last = await session.scalar(select(func.max(Category.sort_order)))
        data["sort_order"] = 0 if last is None else min(last + 1, MAX_SORT_ORDER)
    category = Category(**data)
    session.add(category)
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise ConflictError("Category with this slug already exists") from None
    await invalidate_catalog()
    return category


async def update_category(session: AsyncSession, category_id: int, body: CategoryUpdate) -> Category:
    category = await _category(session, category_id)
    for name, value in body.model_dump(exclude_unset=True).items():
        setattr(category, name, value)
    await session.commit()
    await invalidate_catalog()
    return category


async def delete_category(session: AsyncSession, category_id: int) -> None:
    category = await _category(session, category_id)
    in_use = await session.scalar(
        select(exists().where(Place.category_id == category_id, Place.removed_at.is_(None)))
    )
    if in_use:
        raise ConflictError("Category still has places")
    # Убранные места модератор не видит, и мешать ему они не должны: категорию им меняет сервер.
    substitute = await session.scalar(
        select(Category.id)
        .where(Category.id != category_id)
        .order_by((Category.slug == _FALLBACK_CATEGORY).desc(), Category.sort_order)
        .limit(1)
    )
    if substitute is not None:
        await session.execute(
            update(Place)
            .where(Place.category_id == category_id, Place.removed_at.is_not(None))
            .values(category_id=substitute)
        )
    # Интерес к исчезнувшей категории сервер не принял бы вместе со всем списком пользователя.
    await session.execute(
        update(User)
        .where(category.slug == any_(User.interests))
        .values(interests=func.array_remove(User.interests, category.slug))
        .execution_options(synchronize_session=False)
    )
    await session.delete(category)
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise ConflictError("Category still has places") from None
    await invalidate_catalog()


async def _category(session: AsyncSession, category_id: int) -> Category:
    category = await session.get(Category, category_id)
    if category is None:
        raise NotFoundError("Category not found")
    return category


async def _category_by_slug(session: AsyncSession, slug: str) -> Category:
    category = await session.scalar(select(Category).where(Category.slug == slug))
    if category is None:
        raise InvalidError(f"Unknown category: {slug}")
    return category


# --- Города ---


async def list_cities(session: AsyncSession) -> list[dict]:
    """Города, в которых есть места каталога, — от самых насыщенных к менее насыщенным."""

    async def load() -> list[dict]:
        centroid = func.ST_Centroid(func.ST_Collect(cast(Place.location, Geometry)))
        rows = await session.execute(
            select(Place.city, func.ST_Y(centroid), func.ST_X(centroid), func.count())
            .where(Place.is_published.is_(True), Place.city.is_not(None))
            .group_by(Place.city)
            .order_by(func.count().desc(), Place.city)
        )
        return [
            CityOut(name=name, lat=lat, lon=lon, places_count=count).model_dump()
            for name, lat, lon, count in rows.all()
        ]

    return await cached_catalog("cities", load)


# --- Места ---


async def search_places(
    session: AsyncSession, search: PlaceSearch, include_unpublished: bool = False
) -> PlacePage | dict:
    """Поиск по каталогу. Черновики модератора всегда читаются из базы, остальное — через кэш."""
    if include_unpublished:
        return await _query_places(session, search, published_only=False)

    async def load() -> dict:
        page = await _query_places(session, search, published_only=True)
        return page.model_dump(mode="json")

    return await cached_catalog(search.cache_suffix(), load)


def _in_bbox(min_lon: float, min_lat: float, max_lon: float, max_lat: float) -> ColumnElement[bool]:
    """Место внутри рамки. Рамка с min_lon больше max_lon пересекает 180-й меридиан."""
    width = max_lon - min_lon
    narrow = abs(width) <= _WIDE_BBOX_DEG or -360 <= width <= _WIDE_BBOX_DEG - 360
    finite = math.isfinite(width) and math.isfinite(max_lat - min_lat)
    if not finite or (narrow and abs(max_lat - min_lat) <= _WIDE_BBOX_DEG):
        envelope = cast(func.ST_MakeEnvelope(min_lon, min_lat, max_lon, max_lat, 4326), Geography)
        return func.ST_Intersects(Place.location, envelope)
    # Стороны многоугольника на сфере — кратчайшие дуги: у широкой рамки они уходят далеко от
    # параллелей, при ширине больше 180° охватывают другую половину Земли, а между
    # противоположными точками не определены вовсе.
    point = cast(Place.location, Geometry)
    lat, lon = func.ST_Y(point), func.ST_X(point)
    in_height = lat.between(min(min_lat, max_lat), max(min_lat, max_lat))
    if width >= 360:
        return in_height
    if abs(width) <= _WIDE_BBOX_DEG:
        west, east = min(min_lon, max_lon), max(min_lon, max_lon)
    else:
        west, east = min_lon, max_lon + 360 * max(math.ceil(-width / 360), 0)
    # Долгота рамки может выходить за ±180: карту прокрутили через 180-й меридиан.
    shift = 360 * math.floor((west + 180) / 360)
    turns = (shift - 360, shift, shift + 360)
    return and_(in_height, or_(*(lon.between(west - turn, east - turn) for turn in turns)))


async def _query_places(session: AsyncSession, search: PlaceSearch, published_only: bool) -> PlacePage:
    conditions = [Place.removed_at.is_(None)]
    if published_only:
        conditions.append(Place.is_published.is_(True))
    if search.q:
        text = search.q.strip()
        conditions.append(
            or_(
                Place.name.icontains(text, autoescape=True),
                Place.description.icontains(text, autoescape=True),
            )
        )
    if search.categories:
        conditions.append(
            Place.category_id.in_(select(Category.id).where(Category.slug.in_(search.categories)))
        )
    if search.city:
        conditions.append(func.lower(Place.city) == func.lower(search.city.strip()))
    if search.bbox is not None:
        conditions.append(_in_bbox(*search.bbox))

    distance = None
    if search.has_point:
        origin = geog_point(search.lat, search.lon)
        distance = func.ST_Distance(Place.location, origin)
        if search.radius_m is not None:
            conditions.append(func.ST_DWithin(Place.location, origin, search.radius_m))

    total = await session.scalar(select(func.count()).select_from(Place).where(*conditions))

    columns = (Place, distance.label("distance_m")) if distance is not None else (Place,)
    query = select(*columns).where(*conditions)
    if search.sort is PlaceSort.distance:
        query = query.order_by(distance, Place.id)
    elif search.sort is PlaceSort.name:
        query = query.order_by(Place.name, Place.id)
    else:
        query = query.order_by(Place.popularity.desc(), Place.name, Place.id)
    rows = (await session.execute(query.limit(search.limit).offset(search.offset))).all()

    items = [PlaceOut.from_model(row[0], row[1] if distance is not None else None) for row in rows]
    return PlacePage(items=items, total=total or 0)


async def get_place(session: AsyncSession, place_id: uuid.UUID, viewer: User | None) -> PlaceOut | dict:
    """Карточка места. Неопубликованное место видит только тот, кто правит каталог."""
    if viewer is not None and viewer.can_edit_catalog:
        return PlaceOut.from_model(await _place(session, place_id))

    async def load() -> dict:
        place = await session.get(Place, place_id)
        if place is None or not place.is_published:
            raise NotFoundError("Place not found")
        return PlaceOut.from_model(place).model_dump(mode="json")

    return await cached_catalog(f"place:{place_id}", load)


async def create_place(session: AsyncSession, body: PlaceCreate, editor: User) -> PlaceOut:
    category = await _category_by_slug(session, body.category)
    place = Place(
        **body.model_dump(exclude={"category", "lat", "lon"}),
        category_id=category.id,
        location=_point(body.lat, body.lon),
        source="manual",
        created_by=editor.id,
    )
    session.add(place)
    return await _saved(session, place)


async def update_place(session: AsyncSession, place_id: uuid.UUID, body: PlaceUpdate) -> PlaceOut:
    place = await _place(session, place_id)
    data = body.model_dump(exclude_unset=True)
    # Приложение присылает обратно и то время, которое сервер посчитал сам: своим оно не становится.
    if place.visit_duration_min is None and data.get("visit_duration_min") == visit_minutes(place):
        del data["visit_duration_min"]
    if "category" in data:
        place.category_id = (await _category_by_slug(session, data.pop("category"))).id
    lat, lon = data.pop("lat", None), data.pop("lon", None)
    if (lat is None) != (lon is None):
        raise InvalidError("lat and lon must be given together")
    if lat is not None:
        place.location = _point(lat, lon)
    for name, value in data.items():
        setattr(place, name, value)
    # Место, которое правил модератор, импорт каталога больше не перезаписывает.
    place.source = "manual"
    return await _saved(session, place)


async def delete_place(session: AsyncSession, place_id: uuid.UUID) -> None:
    """Убирает место из каталога. Запись остаётся скрытой, если место стоит в чьей-то поездке либо
    пришло из открытых источников: иначе его вернула бы следующая загрузка."""
    # Пункт поездки, который прямо сейчас добавляют с этим местом, дождётся решения.
    place = await session.scalar(select(Place).where(Place.id == place_id).with_for_update(of=Place))
    if place is None or place.removed_at is not None:
        raise NotFoundError("Place not found")
    in_trip = await session.scalar(
        select(
            exists().where(
                TripItem.place_id == place_id,
                TripItem.deleted_at.is_(None),
                Trip.id == TripItem.trip_id,
                Trip.deleted_at.is_(None),
            )
        )
    )
    if in_trip or place.osm_id is not None or place.wikidata_id is not None:
        place.is_published = False
        place.removed_at = datetime.now(UTC)
        # Местом распоряжается модератор — импорт его больше не публикует.
        place.source = "manual"
    else:
        await _detach_from_trips(session, place)
        await session.delete(place)
    await session.commit()
    await invalidate_catalog()


async def _detach_from_trips(session: AsyncSession, place: Place) -> None:
    """Удалённую поездку может вернуть более поздняя правка: вместо ссылки на место в её пунктах
    остаются его название и координаты. Номер изменения не растёт — устройствам это не новость."""
    point = to_shape(place.location)
    await session.execute(
        update(TripItem)
        .where(TripItem.place_id == place.id)
        .values(
            place_id=None,
            custom_title=place.name,
            custom_lat=point.y,
            custom_lon=point.x,
            server_seq=TripItem.server_seq,
        )
        .execution_options(synchronize_session=False)
    )


async def _place(session: AsyncSession, place_id: uuid.UUID) -> Place:
    place = await session.get(Place, place_id)
    if place is None or place.removed_at is not None:
        raise NotFoundError("Place not found")
    return place


async def _saved(session: AsyncSession, place: Place) -> PlaceOut:
    await session.commit()
    await session.refresh(place)
    await invalidate_catalog()
    return PlaceOut.from_model(place)


def _point(lat: float, lon: float) -> str:
    return f"SRID=4326;POINT({lon} {lat})"
