import hashlib
import json
import uuid
from enum import StrEnum

from fastapi import APIRouter, HTTPException, Query, Response, status
from geoalchemy2 import Geography, Geometry
from sqlalchemy import cast, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import CatalogEditor, OptionalUser, SessionDep
from app.core.cache import catalog_key, get_cache, invalidate_catalog
from app.core.config import get_settings
from app.models.catalog import Category, Place
from app.models.user import Role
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

router = APIRouter(tags=["catalog"])


class PlaceSort(StrEnum):
    popularity = "popularity"
    distance = "distance"
    name = "name"


def geog_point(lat: float, lon: float):
    """Точка в виде geography для запросов PostGIS."""
    return func.ST_GeogFromText(f"SRID=4326;POINT({lon} {lat})")


def _is_editor(user) -> bool:
    return user is not None and user.role in (Role.moderator, Role.admin)


# --- Категории ---


@router.get("/categories", response_model=list[CategoryOut])
async def list_categories(session: SessionDep) -> list[dict]:
    key = await catalog_key("categories")
    cached = await get_cache().get_json(key)
    if cached is not None:
        return cached
    rows = await session.scalars(select(Category).order_by(Category.sort_order, Category.name))
    data = [CategoryOut.model_validate(c).model_dump() for c in rows]
    await get_cache().set_json(key, data, get_settings().catalog_cache_ttl_s)
    return data


@router.post("/categories", response_model=CategoryOut, status_code=status.HTTP_201_CREATED)
async def create_category(body: CategoryCreate, _: CatalogEditor, session: SessionDep) -> Category:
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
        raise HTTPException(status.HTTP_409_CONFLICT, "Category with this slug already exists") from None
    await invalidate_catalog()
    return category


@router.patch("/categories/{category_id}", response_model=CategoryOut)
async def update_category(
    category_id: int, body: CategoryUpdate, _: CatalogEditor, session: SessionDep
) -> Category:
    category = await session.get(Category, category_id)
    if category is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Category not found")
    for field, value in body.model_dump(exclude_unset=True).items():
        setattr(category, field, value)
    await session.commit()
    await invalidate_catalog()
    return category


@router.delete("/categories/{category_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_category(category_id: int, _: CatalogEditor, session: SessionDep) -> Response:
    category = await session.get(Category, category_id)
    if category is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Category not found")
    in_use = await session.scalar(
        select(func.count()).select_from(Place).where(Place.category_id == category_id)
    )
    if in_use:
        raise HTTPException(status.HTTP_409_CONFLICT, "Category still has places")
    await session.delete(category)
    await session.commit()
    await invalidate_catalog()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --- Города ---


@router.get("/cities", response_model=list[CityOut])
async def list_cities(session: SessionDep) -> list[dict]:
    """Города, в которых есть места каталога, — от самых насыщенных к менее насыщенным."""
    key = await catalog_key("cities")
    cached = await get_cache().get_json(key)
    if cached is not None:
        return cached
    centroid = func.ST_Centroid(func.ST_Collect(cast(Place.location, Geometry)))
    rows = await session.execute(
        select(Place.city, func.ST_Y(centroid), func.ST_X(centroid), func.count())
        .where(Place.is_published.is_(True), Place.city.is_not(None))
        .group_by(Place.city)
        .order_by(func.count().desc(), Place.city)
    )
    data = [
        CityOut(name=name, lat=lat, lon=lon, places_count=count).model_dump()
        for name, lat, lon, count in rows.all()
    ]
    await get_cache().set_json(key, data, get_settings().catalog_cache_ttl_s)
    return data


# --- Места ---


async def _category_or_422(session: AsyncSession, slug: str) -> Category:
    category = await session.scalar(select(Category).where(Category.slug == slug))
    if category is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"Unknown category: {slug}")
    return category


@router.get("/places", response_model=PlacePage)
async def list_places(
    session: SessionDep,
    user: OptionalUser,
    q: str | None = Query(default=None, max_length=200, description="Поиск по названию и описанию"),
    categories: str | None = Query(default=None, description="Slug'и категорий через запятую"),
    city: str | None = Query(default=None, max_length=200),
    lat: float | None = Query(default=None, ge=-90, le=90),
    lon: float | None = Query(default=None, ge=-180, le=180),
    radius_m: float | None = Query(default=None, gt=0, le=500_000),
    bbox: str | None = Query(default=None, description="minLon,minLat,maxLon,maxLat"),
    sort: PlaceSort = PlaceSort.popularity,
    include_unpublished: bool = False,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> PlacePage | dict:
    has_point = lat is not None and lon is not None
    if (lat is None) != (lon is None):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "lat and lon must be given together")
    if (radius_m is not None or sort is PlaceSort.distance) and not has_point:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, "radius_m and sort=distance require lat and lon"
        )

    envelope = None
    if bbox is not None:
        try:
            min_lon, min_lat, max_lon, max_lat = (float(v) for v in bbox.split(","))
        except ValueError:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT, "bbox must be minLon,minLat,maxLon,maxLat"
            ) from None
        envelope = cast(func.ST_MakeEnvelope(min_lon, min_lat, max_lon, max_lat, 4326), Geography)

    show_unpublished = include_unpublished and _is_editor(user)
    slugs = sorted({s.strip() for s in categories.split(",") if s.strip()}) if categories else []

    # Кэшируется только общедоступная выдача; черновики модератора всегда читаются из базы.
    cache_key = None
    if not show_unpublished:
        params = [q, slugs, city, lat, lon, radius_m, bbox, sort.value, limit, offset]
        digest = hashlib.sha256(json.dumps(params, ensure_ascii=False).encode()).hexdigest()[:32]
        cache_key = await catalog_key(f"places:{digest}")
        cached = await get_cache().get_json(cache_key)
        if cached is not None:
            return cached

    conditions = []
    if not show_unpublished:
        conditions.append(Place.is_published.is_(True))
    if q:
        pattern = f"%{q.strip()}%"
        conditions.append(or_(Place.name.ilike(pattern), Place.description.ilike(pattern)))
    if slugs:
        conditions.append(Place.category_id.in_(select(Category.id).where(Category.slug.in_(slugs))))
    if city:
        conditions.append(Place.city.ilike(city.strip()))
    if envelope is not None:
        conditions.append(func.ST_Intersects(Place.location, envelope))

    distance = func.ST_Distance(Place.location, geog_point(lat, lon)) if has_point else None
    if radius_m is not None:
        conditions.append(func.ST_DWithin(Place.location, geog_point(lat, lon), radius_m))

    total = await session.scalar(select(func.count()).select_from(Place).where(*conditions))

    if distance is not None:
        query = select(Place, distance.label("distance_m")).where(*conditions)
    else:
        query = select(Place).where(*conditions)
    if sort is PlaceSort.distance:
        query = query.order_by(distance, Place.id)
    elif sort is PlaceSort.name:
        query = query.order_by(Place.name, Place.id)
    else:
        query = query.order_by(Place.popularity.desc(), Place.id)
    rows = (await session.execute(query.limit(limit).offset(offset))).all()

    items = [PlaceOut.from_model(row[0], row[1] if distance is not None else None) for row in rows]
    page = PlacePage(items=items, total=total or 0)
    if cache_key is not None:
        await get_cache().set_json(
            cache_key, page.model_dump(mode="json"), get_settings().catalog_cache_ttl_s
        )
    return page


@router.get("/places/{place_id}", response_model=PlaceOut)
async def get_place(place_id: uuid.UUID, session: SessionDep, user: OptionalUser) -> PlaceOut | dict:
    editor = _is_editor(user)
    key = await catalog_key(f"place:{place_id}")
    if not editor:
        cached = await get_cache().get_json(key)
        if cached is not None:
            return cached
    place = await session.get(Place, place_id)
    if place is None or (not place.is_published and not editor):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Place not found")
    out = PlaceOut.from_model(place)
    if place.is_published:
        await get_cache().set_json(key, out.model_dump(mode="json"), get_settings().catalog_cache_ttl_s)
    return out


@router.post("/places", response_model=PlaceOut, status_code=status.HTTP_201_CREATED)
async def create_place(body: PlaceCreate, editor: CatalogEditor, session: SessionDep) -> PlaceOut:
    category = await _category_or_422(session, body.category)
    data = body.model_dump(exclude={"category", "lat", "lon"})
    place = Place(
        **data,
        category_id=category.id,
        location=f"SRID=4326;POINT({body.lon} {body.lat})",
        source="manual",
        created_by=editor.id,
    )
    session.add(place)
    await session.commit()
    await session.refresh(place)
    await invalidate_catalog()
    return PlaceOut.from_model(place)


@router.patch("/places/{place_id}", response_model=PlaceOut)
async def update_place(
    place_id: uuid.UUID, body: PlaceUpdate, _: CatalogEditor, session: SessionDep
) -> PlaceOut:
    place = await session.get(Place, place_id)
    if place is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Place not found")
    data = body.model_dump(exclude_unset=True)
    if "category" in data:
        place.category_id = (await _category_or_422(session, data.pop("category"))).id
    lat, lon = data.pop("lat", None), data.pop("lon", None)
    if (lat is None) != (lon is None):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "lat and lon must be given together")
    if lat is not None:
        place.location = f"SRID=4326;POINT({lon} {lat})"
    for field, value in data.items():
        setattr(place, field, value)
    # Место, которое правил модератор, импорт каталога больше не перезаписывает.
    place.source = "manual"
    await session.commit()
    await session.refresh(place)
    await invalidate_catalog()
    return PlaceOut.from_model(place)


@router.delete("/places/{place_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_place(place_id: uuid.UUID, _: CatalogEditor, session: SessionDep) -> Response:
    place = await session.get(Place, place_id)
    if place is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Place not found")
    await session.delete(place)
    await session.commit()
    await invalidate_catalog()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
