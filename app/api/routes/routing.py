from datetime import datetime, timedelta

from fastapi import APIRouter, Query
from geoalchemy2 import Geometry
from sqlalchemy import cast, func, select

from app.api.deps import CurrentUser, SessionDep
from app.api.routes.catalog import geog_point
from app.models.catalog import Place
from app.schemas.catalog import PlaceOut
from app.schemas.routing import PlanDay, PlanOut, PlanRequest, PlanStop, Profile, RouteOut, RouteRequest
from app.services.recommender import Candidate, build_plan, interest_score
from app.services.routing import build_route

router = APIRouter(tags=["routing"])

# Радиус поиска мест по умолчанию: пешком — в пределах города, на машине — по области.
DEFAULT_RADIUS_KM = {Profile.foot: 6.0, Profile.car: 90.0}
# Сколько мест-кандидатов максимум передаётся в алгоритм.
MAX_CANDIDATES = 400


@router.post("/routes", response_model=RouteOut)
async def create_route(body: RouteRequest, _: CurrentUser, session: SessionDep) -> RouteOut:
    """Маршрут через точки в заданном порядке."""
    return await build_route(session, body.profile, body.points)


async def _load_candidates(
    session, lat: float, lon: float, radius_km: float, exclude: list | None = None
) -> list[tuple[Place, float, float, float]]:
    geometry = cast(Place.location, Geometry)
    query = (
        select(
            Place,
            func.ST_Y(geometry),
            func.ST_X(geometry),
            func.ST_Distance(Place.location, geog_point(lat, lon)),
        )
        .where(
            Place.is_published.is_(True),
            func.ST_DWithin(Place.location, geog_point(lat, lon), radius_km * 1000),
        )
        .order_by(Place.popularity.desc(), Place.id)
        .limit(MAX_CANDIDATES)
    )
    if exclude:
        query = query.where(Place.id.not_in(exclude))
    return [tuple(row) for row in (await session.execute(query)).all()]


def _to_candidate(place: Place, lat: float, lon: float) -> Candidate:
    return Candidate(
        id=place.id,
        lat=lat,
        lon=lon,
        category=place.category.slug,
        popularity=place.popularity,
        visit_min=place.visit_duration_min or place.category.default_visit_min,
    )


@router.post("/recommendations/plan", response_model=PlanOut)
async def recommend_plan(body: PlanRequest, user: CurrentUser, session: SessionDep) -> PlanOut:
    """Предварительный маршрут по дням с учётом интересов, длительности и расстояний.

    План не сохраняется: приложение показывает его пользователю и превращает в поездку."""
    interests = set(body.interests if body.interests is not None else user.interests)
    radius_km = body.radius_km or DEFAULT_RADIUS_KM[body.profile]
    rows = await _load_candidates(session, body.start.lat, body.start.lon, radius_km, body.exclude_place_ids)
    places = {place.id: place for place, *_ in rows}
    candidates = [_to_candidate(place, lat, lon) for place, lat, lon, _ in rows]

    plan = build_plan(
        candidates,
        interests=interests,
        days=body.days,
        start=(body.start.lat, body.start.lon),
        profile=body.profile.value,
        pace=body.pace.value,
    )

    day_start = datetime.combine(datetime.min, body.day_start)
    days = []
    for index, day in enumerate(plan):
        stops = [
            PlanStop(
                place=PlaceOut.from_model(places[stop.candidate.id]),
                start_time=(day_start + timedelta(minutes=stop.arrive_min)).time(),
                duration_min=stop.candidate.visit_min,
                travel_distance_m=stop.travel_distance_m,
                travel_duration_s=stop.travel_duration_s,
            )
            for stop in day.stops
        ]
        days.append(
            PlanDay(day_index=index, stops=stops, distance_m=day.distance_m, duration_min=day.duration_min)
        )
    return PlanOut(profile=body.profile, days=days)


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
    interests = set(user.interests)
    rows = await _load_candidates(session, lat, lon, radius_km)

    def rank(row: tuple[Place, float, float, float]) -> float:
        place, place_lat, place_lon, distance_m = row
        # Чем дальше место, тем ниже оно в выдаче: на границе радиуса оценка падает вдвое.
        proximity = 1 / (1 + distance_m / (radius_km * 1000))
        return interest_score(_to_candidate(place, place_lat, place_lon), interests) * proximity

    ranked = sorted(rows, key=rank, reverse=True)[:limit]
    return [PlaceOut.from_model(place, distance_m) for place, _, _, distance_m in ranked]
