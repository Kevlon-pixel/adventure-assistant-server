from fastapi import APIRouter, Query

from app.api.deps import CurrentUser, SessionDep
from app.schemas.catalog import PlaceOut
from app.schemas.routing import PlanOut, PlanRequest, RouteOut, RouteRequest
from app.services import recommendations
from app.services.routing import build_route

router = APIRouter(tags=["routing"])


@router.post("/routes", response_model=RouteOut)
async def create_route(body: RouteRequest, _: CurrentUser, session: SessionDep) -> RouteOut:
    """Маршрут через точки в заданном порядке."""
    return await build_route(session, body.profile, body.points)


@router.post("/recommendations/plan", response_model=PlanOut)
async def recommend_plan(body: PlanRequest, user: CurrentUser, session: SessionDep) -> PlanOut:
    """Предварительный маршрут по дням. План не сохраняется: приложение показывает его
    пользователю и превращает в поездку."""
    return await recommendations.recommend_plan(session, user, body)


@router.get("/recommendations/places", response_model=list[PlaceOut])
async def recommend_places(
    user: CurrentUser,
    session: SessionDep,
    lat: float = Query(ge=-90, le=90),
    lon: float = Query(ge=-180, le=180),
    radius_km: float = Query(default=30, gt=0, le=300),
    limit: int = Query(default=20, ge=1, le=100),
) -> list[PlaceOut]:
    """Места рядом, упорядоченные под интересы пользователя."""
    return await recommendations.recommend_places(session, user, lat, lon, radius_km, limit)
