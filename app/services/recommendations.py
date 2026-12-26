"""Рекомендации: отбор мест-кандидатов из базы и превращение плана в ответ API.

Сам алгоритм — в `recommender.py`, он о базе не знает; здесь то, что вокруг него.
"""

import asyncio
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, time, timedelta

from geoalchemy2 import Geometry
from sqlalchemy import and_, cast, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictError, NotFoundError, OverloadedError
from app.core.types import Profile
from app.models.area import Area, Hotel
from app.models.catalog import Category, Place
from app.models.user import User
from app.schemas.catalog import PlaceOut
from app.schemas.routing import PlanDay, PlanOut, PlanRequest, PlanStop, RouteLeg
from app.schemas.trip_plan import (
    Highlight,
    TripPlanDay,
    TripPlanDestination,
    TripPlanOut,
    TripPlanRequest,
    UncoveredInterests,
)
from app.services.geo import DETOUR_FACTOR, SPEED_KMH, geog_point
from app.services.recommender import (
    DAY_BUDGET_MIN,
    TRIP_MAX_KM,
    Candidate,
    CityStay,
    DayPlan,
    build_plan,
    build_trip,
    find_outstanding,
    interest_score,
    without_places,
)

# Радиус поиска мест по умолчанию: пешком — в пределах города, на машине — по области.
DEFAULT_RADIUS_KM = {Profile.foot: 6.0, Profile.car: 90.0}
# Сколько самых известных мест передаётся в алгоритм.
MAX_CANDIDATES = 400
# Сколько мест каждой категории из интересов добавляется сверх них городу поездки: иначе
# малоизвестные категории, например пляжи, не попали бы в подбор.
MAX_PER_INTEREST = 210

# Сколько выдающихся мест города предлагается сверх плана.
MAX_HIGHLIGHTS = 3

# Сколько поездок по городам один процесс сервера подбирает одновременно. Потоки Python делят
# одно ядро: два подбора сразу не быстрее, чем по очереди, зато остальные запросы ждут вдвое дольше.
MAX_TRIP_PLANS = 1
# На сколько дней вместе могут быть поездки, ждущие очереди. Счёт по дням, а не по запросам: длинная
# поездка подбирается в десятки раз дольше короткой, и обычных запросов поместится много.
MAX_WAITING_TRIP_DAYS = 100
# Сколько ждать очереди и через сколько предлагать повторить запрос, если она не подошла.
TRIP_PLAN_WAIT_S = 5
TRIP_PLAN_RETRY_S = 5


class AreasNotReadyError(ConflictError):
    """Места городов ещё не загружены: подбирать не из чего."""

    def __init__(self, area_ids: list[uuid.UUID]) -> None:
        super().__init__("area_not_ready")
        self.area_ids = area_ids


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

    days = [
        PlanDay(
            day_index=index,
            stops=_plan_stops(day, places, request.day_start),
            distance_m=day.distance_m,
            duration_min=day.duration_min,
        )
        for index, day in enumerate(plan)
    ]
    return PlanOut(profile=request.profile, days=days)


def _plan_stops(day: DayPlan, places: dict[uuid.UUID, Place], day_start: time) -> list[PlanStop]:
    start = datetime.combine(datetime.min, day_start)
    return [
        PlanStop(
            place=PlaceOut.from_model(places[stop.candidate.id]),
            start_time=(start + timedelta(minutes=stop.arrive_min)).time(),
            duration_min=stop.candidate.visit_min,
            travel_distance_m=stop.travel_distance_m,
            travel_duration_s=stop.travel_duration_s,
        )
        for stop in day.stops
    ]


_trip_plans = asyncio.Semaphore(MAX_TRIP_PLANS)
_waiting_trip_days = 0


@asynccontextmanager
async def _trip_plan_slot(days: int) -> AsyncIterator[None]:
    """Место среди одновременных подборов. Лишний запрос быстро получает отказ, а не долгую очередь."""
    global _waiting_trip_days
    overloaded = OverloadedError("Too many trips are being planned, try again later", TRIP_PLAN_RETRY_S)
    if _trip_plans.locked() and _waiting_trip_days + days > MAX_WAITING_TRIP_DAYS:
        raise overloaded
    _waiting_trip_days += days
    try:
        await asyncio.wait_for(_trip_plans.acquire(), TRIP_PLAN_WAIT_S)
    except TimeoutError:
        raise overloaded from None
    finally:
        _waiting_trip_days -= days
    try:
        yield
    finally:
        _trip_plans.release()


async def recommend_trip(session: AsyncSession, user: User | None, request: TripPlanRequest) -> TripPlanOut:
    """План поездки по городам: каждый день начинается от точки старта города и возвращается к ней."""
    saved = user.interests if user is not None else []
    await _check_areas(session, [d.area_id for d in request.destinations if d.area_id is not None])
    # Словарь убирает повторы и сохраняет порядок, в котором интересы прислало приложение.
    interests = list(dict.fromkeys(request.interests if request.interests is not None else saved))

    # Пока запрос ждёт очереди и считает, соединение с базой возвращено: иначе несколько
    # подборов заняли бы их все, и остальным запросам не досталось бы ни одного.
    await session.close()
    async with _trip_plan_slot(sum(destination.days for destination in request.destinations)):
        stays = [
            await _city_stay(session, destination, set(interests), request)
            for destination in request.destinations
        ]
        await session.close()
        # Расчёт занимает заметное время; в отдельном потоке он не задерживает другие запросы.
        trip = await asyncio.to_thread(
            build_trip, stays, set(interests), request.profile, request.pace, request.include_place_ids
        )

    chosen = {stop.candidate.id for plan in trip for day in plan for stop in day.stops}
    outstanding = find_outstanding(stays, chosen)
    # С запасом: какое-то из мест за время расчёта могли скрыть.
    spare = {c.id for found in outstanding for c in found[: 2 * MAX_HIGHLIGHTS]}
    rows = await session.scalars(
        select(Place).where(Place.id.in_(chosen | spare), Place.is_published.is_(True))
    )
    places = {place.id: place for place in rows}
    # За время расчёта место могли скрыть или удалить: дни остаются без него.
    gone = chosen - places.keys()
    trip = [
        [without_places(day, gone, stay.start, request.profile) for day in plan]
        for stay, plan in zip(stays, trip, strict=True)
    ]

    days: list[TripPlanDay] = []
    uncovered: list[UncoveredInterests] = []
    for destination_index, plan in enumerate(trip):
        for day in plan:
            back = RouteLeg(distance_m=day.return_distance_m, duration_s=day.return_duration_s)
            days.append(
                TripPlanDay(
                    day_index=len(days),
                    destination_index=destination_index,
                    stops=_plan_stops(day, places, request.day_start),
                    distance_m=day.distance_m,
                    duration_min=day.duration_min,
                    return_leg=back if day.stops else None,
                    approximate=True,
                )
            )
        covered = {stop.candidate.category for day in plan for stop in day.stops}
        if missing := [interest for interest in interests if interest not in covered]:
            uncovered.append(UncoveredInterests(destination_index=destination_index, interests=missing))
    return TripPlanOut(
        profile=request.profile,
        days=days,
        uncovered_interests=uncovered,
        highlights=[
            Highlight(destination_index=index, place=PlaceOut.from_model(place))
            for index, found in enumerate(outstanding)
            for place in [places[c.id] for c in found if c.id in places][:MAX_HIGHLIGHTS]
        ],
        # Словарь убирает повторы и сохраняет порядок.
        unplaced_place_ids=[
            place_id
            for place_id in dict.fromkeys(request.include_place_ids)
            if place_id not in chosen or place_id in gone
        ],
    )


async def _check_areas(session: AsyncSession, area_ids: list[uuid.UUID]) -> None:
    if not area_ids:
        return
    rows = await session.execute(select(Area.id, Area.loaded_at).where(Area.id.in_(area_ids)))
    loaded_at = {row.id: row.loaded_at for row in rows}
    if any(area_id not in loaded_at for area_id in area_ids):
        raise NotFoundError("Area not found")
    # Смотрим на время загрузки, а не на состояние: обновляемая область годится с прежними местами.
    if waiting := [area_id for area_id in dict.fromkeys(area_ids) if loaded_at[area_id] is None]:
        raise AreasNotReadyError(waiting)


async def _city_stay(
    session: AsyncSession, city: TripPlanDestination, interests: set[str], request: TripPlanRequest
) -> CityStay:
    """Город поездки с местами для подбора: MAX_CANDIDATES самых известных, вдобавок места по
    интересам и выбранные пользователем. Они читаются без описаний: на поездку их тысячи, а в план
    попадут десятки."""
    start = city.start or city
    geometry = cast(Place.location, Geometry)
    visit_min = func.coalesce(Place.visit_duration_min, Category.default_visit_min)
    # Места, до которых за день не добраться и не вернуться, отсеиваются сразу: иначе в большом
    # круге известные, но далёкие места вытеснили бы из кандидатов всё, что рядом со стартом.
    distance_m = func.ST_Distance(Place.location, geog_point(start.lat, start.lon))
    metres_per_min = SPEED_KMH[request.profile] * 1000 / 60 / DETOUR_FACTOR
    # Запас — на то, что PostGIS мерит по эллипсоиду, а подбор по сфере. Точно проверит он сам.
    travel_min = distance_m * 2 / metres_per_min * 0.99
    # При равной известности порядок решает название: номера у мест случайные, и после повторной
    # загрузки каталога план был бы другим.
    by_popularity = (Place.popularity.desc(), Place.name, Place.id)
    # Места рядом находятся один раз, по индексу, и дальше запрос работает только с ними:
    # его время не должно зависеть от размера всего каталога. Предел у каждой категории свой:
    # многочисленные музеи не должны вытеснить пляжи.
    near = (
        select(
            Place.id,
            func.row_number().over(order_by=by_popularity).label("rank"),
            func.row_number().over(partition_by=Category.slug, order_by=by_popularity).label("category_rank"),
        )
        .join(Category, Category.id == Place.category_id)
        .where(
            Place.is_published.is_(True),
            func.ST_DWithin(Place.location, geog_point(city.lat, city.lon), city.radius_km * 1000),
            travel_min <= TRIP_MAX_KM[request.profile] * 60 / SPEED_KMH[request.profile],
            travel_min + visit_min <= DAY_BUDGET_MIN[request.pace],
            # В каталог региона попадают и отели, отмеченные в источнике как памятники архитектуры.
            ~exists().where(Hotel.osm_type == Place.osm_type, Hotel.osm_id == Place.osm_id),
        )
        .subquery()
    )
    query = (
        select(Place.id, func.ST_Y(geometry), func.ST_X(geometry), Category.slug, Place.popularity, visit_min)
        .join(near, near.c.id == Place.id)
        .join(Category, Category.id == Place.category_id)
        .where(
            or_(
                near.c.rank <= MAX_CANDIDATES,
                and_(Category.slug.in_(interests), near.c.category_rank <= MAX_PER_INTEREST),
                near.c.id.in_(request.include_place_ids),
            )
        )
        .order_by(*by_popularity)
    )
    return CityStay(
        center=(city.lat, city.lon),
        start=(start.lat, start.lon),
        days=city.days,
        candidates=[Candidate(*row) for row in await session.execute(query)],
    )


async def recommend_places(
    session: AsyncSession, user: User, lat: float, lon: float, radius_km: float, limit: int
) -> list[PlaceOut]:
    """Места рядом, упорядоченные под интересы пользователя."""
    interests = set(user.interests)

    def rank(item: NearbyPlace) -> float:
        # Чем дальше место, тем ниже оно в выдаче: на границе радиуса оценка падает вдвое.
        proximity = 1 / (1 + item.distance_m / (radius_km * 1000))
        return interest_score(item.candidate, interests) * proximity

    nearby = await nearby_places(session, lat, lon, radius_km)
    ranked = sorted(nearby, key=rank, reverse=True)
    return [PlaceOut.from_model(item.place, item.distance_m) for item in ranked[:limit]]
