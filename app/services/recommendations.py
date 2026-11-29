"""Рекомендации: отбор мест-кандидатов из базы и превращение плана в ответ API.

Сам алгоритм — в `recommender.py`, он о базе не знает; здесь то, что вокруг него.
"""

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

from geoalchemy2 import Geometry
from sqlalchemy import cast, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.types import Profile
from app.models.catalog import Place
from app.models.user import User
from app.schemas.catalog import PlaceOut
from app.schemas.routing import PlanDay, PlanOut, PlanRequest, PlanStop
from app.services.geo import geog_point
from app.services.recommender import Candidate, build_plan, interest_score

# Радиус поиска мест по умолчанию: пешком — в пределах города, на машине — по области.
DEFAULT_RADIUS_KM = {Profile.foot: 6.0, Profile.car: 90.0}
# Сколько мест-кандидатов максимум передаётся в алгоритм.
MAX_CANDIDATES = 400


@dataclass(frozen=True)
class NearbyPlace:
    """Место каталога вместе с координатами и расстоянием до точки отсчёта."""

    place: Place
    lat: float
    lon: float
    distance_m: float

    @property
    def candidate(self) -> Candidate:
        return Candidate(
            id=self.place.id,
            lat=self.lat,
            lon=self.lon,
            category=self.place.category.slug,
            popularity=self.place.popularity,
            visit_min=self.place.visit_duration_min or self.place.category.default_visit_min,
        )


async def nearby_places(
    session: AsyncSession, lat: float, lon: float, radius_km: float, exclude: list[uuid.UUID] | None = None
) -> list[NearbyPlace]:
    """Опубликованные места в радиусе, от самых известных; не больше MAX_CANDIDATES."""
    geometry = cast(Place.location, Geometry)
    origin = geog_point(lat, lon)
    query = (
        select(Place, func.ST_Y(geometry), func.ST_X(geometry), func.ST_Distance(Place.location, origin))
        .where(Place.is_published.is_(True), func.ST_DWithin(Place.location, origin, radius_km * 1000))
        .order_by(Place.popularity.desc(), Place.id)
        .limit(MAX_CANDIDATES)
    )
    if exclude:
        query = query.where(Place.id.not_in(exclude))
    return [NearbyPlace(*row) for row in (await session.execute(query)).all()]


async def recommend_plan(session: AsyncSession, user: User | None, request: PlanRequest) -> PlanOut:
    """Предварительный маршрут по дням с учётом интересов, длительности и расстояний.

    Интересы берутся из запроса, а если их там нет — из профиля. У гостя профиля нет:
    без интересов в запросе план строится только по известности мест.
    """
    saved = user.interests if user is not None else []
    interests = set(request.interests if request.interests is not None else saved)
    radius_km = request.radius_km or DEFAULT_RADIUS_KM[request.profile]
    nearby = await nearby_places(
        session, request.start.lat, request.start.lon, radius_km, request.exclude_place_ids
    )
    places = {item.place.id: item.place for item in nearby}
    plan = build_plan(
        [item.candidate for item in nearby],
        interests=interests,
        days=request.days,
        start=(request.start.lat, request.start.lon),
        profile=request.profile,
        pace=request.pace,
    )

    day_start = datetime.combine(datetime.min, request.day_start)
    days = [
        PlanDay(
            day_index=index,
            stops=[
                PlanStop(
                    place=PlaceOut.from_model(places[stop.candidate.id]),
                    start_time=(day_start + timedelta(minutes=stop.arrive_min)).time(),
                    duration_min=stop.candidate.visit_min,
                    travel_distance_m=stop.travel_distance_m,
                    travel_duration_s=stop.travel_duration_s,
                )
                for stop in day.stops
            ],
            distance_m=day.distance_m,
            duration_min=day.duration_min,
        )
        for index, day in enumerate(plan)
    ]
    return PlanOut(profile=request.profile, days=days)


async def recommend_places(
    session: AsyncSession, user: User, lat: float, lon: float, radius_km: float, limit: int
) -> list[PlaceOut]:
    """Места рядом, упорядоченные под интересы пользователя."""
    interests = set(user.interests)

    def rank(item: NearbyPlace) -> float:
        # Чем дальше место, тем ниже оно в выдаче: на границе радиуса оценка падает вдвое.
        proximity = 1 / (1 + item.distance_m / (radius_km * 1000))
        return interest_score(item.candidate, interests) * proximity

    ranked = sorted(await nearby_places(session, lat, lon, radius_km), key=rank, reverse=True)
    return [PlaceOut.from_model(item.place, item.distance_m) for item in ranked[:limit]]
