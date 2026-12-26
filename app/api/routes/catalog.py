import uuid
from typing import Annotated

from fastapi import APIRouter, HTTPException, Path, Query, Response, status

from app.api.deps import CatalogEditor, OptionalUser, SessionDep
from app.models.catalog import Category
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
from app.schemas.text import Text
from app.schemas.trip import MAX_INTEGER
from app.services import catalog
from app.services.catalog import PlaceSearch, PlaceSort

router = APIRouter(tags=["catalog"])

CategoryId = Annotated[int, Path(ge=1, le=MAX_INTEGER)]


def _no_content() -> Response:
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --- Категории ---


@router.get("/categories", response_model=list[CategoryOut])
async def list_categories(session: SessionDep) -> list[dict]:
    return await catalog.list_categories(session)


@router.post("/categories", response_model=CategoryOut, status_code=status.HTTP_201_CREATED)
async def create_category(body: CategoryCreate, _: CatalogEditor, session: SessionDep) -> Category:
    return await catalog.create_category(session, body)


@router.patch("/categories/{category_id}", response_model=CategoryOut)
async def update_category(
    category_id: CategoryId, body: CategoryUpdate, _: CatalogEditor, session: SessionDep
) -> Category:
    return await catalog.update_category(session, category_id, body)


@router.delete("/categories/{category_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_category(category_id: CategoryId, _: CatalogEditor, session: SessionDep) -> Response:
    await catalog.delete_category(session, category_id)
    return _no_content()


# --- Города ---


@router.get("/cities", response_model=list[CityOut])
async def list_cities(session: SessionDep) -> list[dict]:
    return await catalog.list_cities(session)


# --- Места ---


def _unprocessable(detail: str) -> HTTPException:
    return HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail)


def _parse_bbox(raw: str | None) -> tuple[float, float, float, float] | None:
    if raw is None:
        return None
    try:
        min_lon, min_lat, max_lon, max_lat = (float(v) for v in raw.split(","))
    except ValueError:
        raise _unprocessable("bbox must be minLon,minLat,maxLon,maxLat") from None
    return min_lon, min_lat, max_lon, max_lat


@router.get("/places", response_model=PlacePage)
async def list_places(
    session: SessionDep,
    user: OptionalUser,
    q: Text | None = Query(default=None, max_length=200, description="Поиск по названию и описанию"),
    categories: Text | None = Query(default=None, description="Slug'и категорий через запятую"),
    city: Text | None = Query(default=None, max_length=200),
    lat: float | None = Query(default=None, ge=-90, le=90),
    lon: float | None = Query(default=None, ge=-180, le=180),
    radius_m: float | None = Query(default=None, gt=0, le=500_000),
    bbox: str | None = Query(default=None, description="minLon,minLat,maxLon,maxLat"),
    sort: PlaceSort = PlaceSort.popularity,
    include_unpublished: bool = False,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0, le=MAX_INTEGER),
) -> PlacePage | dict:
    if (lat is None) != (lon is None):
        raise _unprocessable("lat and lon must be given together")
    if (radius_m is not None or sort is PlaceSort.distance) and lat is None:
        raise _unprocessable("radius_m and sort=distance require lat and lon")
    search = PlaceSearch(
        q=q,
        categories=sorted({s.strip() for s in categories.split(",") if s.strip()}) if categories else [],
        city=city,
        lat=lat,
        lon=lon,
        radius_m=radius_m,
        bbox=_parse_bbox(bbox),
        sort=sort,
        limit=limit,
        offset=offset,
    )
    # Черновики показываются только тому, кто правит каталог; остальным флаг ничего не даёт.
    drafts = include_unpublished and user is not None and user.can_edit_catalog
    return await catalog.search_places(session, search, include_unpublished=drafts)


@router.get("/places/{place_id}", response_model=PlaceOut)
async def get_place(place_id: uuid.UUID, session: SessionDep, user: OptionalUser) -> PlaceOut | dict:
    return await catalog.get_place(session, place_id, viewer=user)


@router.post("/places", response_model=PlaceOut, status_code=status.HTTP_201_CREATED)
async def create_place(body: PlaceCreate, editor: CatalogEditor, session: SessionDep) -> PlaceOut:
    return await catalog.create_place(session, body, editor)


@router.patch("/places/{place_id}", response_model=PlaceOut)
async def update_place(
    place_id: uuid.UUID, body: PlaceUpdate, _: CatalogEditor, session: SessionDep
) -> PlaceOut:
    return await catalog.update_place(session, place_id, body)


@router.delete("/places/{place_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_place(place_id: uuid.UUID, _: CatalogEditor, session: SessionDep) -> Response:
    await catalog.delete_place(session, place_id)
    return _no_content()
