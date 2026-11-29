"""Каталог мест: чтение с кэшем и правка.

Общедоступные ответы кэшируются целиком; любая правка сбрасывает кэш сменой версии
(`invalidate_catalog`). Выдача с неопубликованными местами для модератора не кэшируется.
"""

import hashlib
import json
import uuid
from dataclasses import asdict, dataclass, field
from enum import StrEnum

from geoalchemy2 import Geography, Geometry
from sqlalchemy import cast, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.cache import cached_catalog, invalidate_catalog
from app.core.errors import ConflictError, InvalidError, NotFoundError
from app.models.catalog import Category, Place
from app.models.user import User
from app.schemas.catalog import (
    CategoryCreate,
    CategoryOut,
    CategoryUpdate,
    CityOut,
    PlaceCreate,
    PlaceOut,
    PlacePage,
    PlaceUpdate,
)
from app.services.geo import geog_point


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
        data["sort_order"] = 0 if last is None else last + 1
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
        select(func.count()).select_from(Place).where(Place.category_id == category_id)
    )
    if in_use:
        raise ConflictError("Category still has places")
    await session.delete(category)
    await session.commit()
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


async def _query_places(session: AsyncSession, search: PlaceSearch, published_only: bool) -> PlacePage:
    conditions = []
    if published_only:
        conditions.append(Place.is_published.is_(True))
    if search.q:
        pattern = f"%{search.q.strip()}%"
        conditions.append(or_(Place.name.ilike(pattern), Place.description.ilike(pattern)))
    if search.categories:
        conditions.append(
            Place.category_id.in_(select(Category.id).where(Category.slug.in_(search.categories)))
        )
    if search.city:
        conditions.append(Place.city.ilike(search.city.strip()))
    if search.bbox is not None:
        envelope = cast(func.ST_MakeEnvelope(*search.bbox, 4326), Geography)
        conditions.append(func.ST_Intersects(Place.location, envelope))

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
        query = query.order_by(Place.popularity.desc(), Place.id)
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
    await session.delete(await _place(session, place_id))
    await session.commit()
    await invalidate_catalog()


async def _place(session: AsyncSession, place_id: uuid.UUID) -> Place:
    place = await session.get(Place, place_id)
    if place is None:
        raise NotFoundError("Place not found")
    return place


async def _saved(session: AsyncSession, place: Place) -> PlaceOut:
    await session.commit()
    await session.refresh(place)
    await invalidate_catalog()
    return PlaceOut.from_model(place)


def _point(lat: float, lon: float) -> str:
    return f"SRID=4326;POINT({lon} {lat})"
