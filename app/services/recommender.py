"""Генерация предварительного маршрута по интересам, длительности поездки и расстояниям.

Задача — разновидность «задачи ориентирования»: из множества мест с разной ценностью
выбрать и упорядочить те, что укладываются в дневной бюджет времени. Точное решение
NP-трудно, поэтому используется жадная эвристика с последующим улучшением порядка:

1. каждому месту считается оценка по совпадению с интересами и известности;
2. день заполняется жадно: берётся место с лучшим отношением оценки к затратам времени,
   пока хватает бюджета с учётом дороги обратно к точке старта;
3. порядок посещения внутри дня улучшается перестановками 2-opt.

`build_plan` раскладывает так одну точку старта и один район, `build_trip` — поездку по городам,
где вдобавок каждый интерес должен быть представлен в каждом городе.

Модуль не знает о базе и HTTP — это чистые функции, их легко проверять тестами.
"""

import uuid
from collections import Counter
from collections.abc import Callable, Collection
from dataclasses import dataclass
from itertools import accumulate, pairwise
from math import asin, ceil, cos, dist, radians, sin

from app.core.types import Pace, Profile
from app.services.geo import DETOUR_FACTOR, EARTH_RADIUS_M, SPEED_KMH, estimate_travel, haversine_m

# Бюджет активного времени в день (осмотр плюс переезды), минуты.
DAY_BUDGET_MIN = {Pace.relaxed: 300, Pace.normal: 420, Pace.intense: 540}

# Место вне интересов не исключается, а сильно штрафуется: иначе при узких интересах
# день останется пустым, хотя рядом есть знаковые объекты.
OFF_INTEREST_WEIGHT = 0.15
# Каждое следующее место той же категории за день ценится ниже — план получается разнообразнее.
SAME_CATEGORY_DECAY = 0.8
# Сколько кандидатов на день оставлять после отбора по оценке.
POOL_PER_DAY = 15
# То же для поездки по городам. Радиус города задан и для машины, и для пешехода; при меньшем
# отборе пешеход ходил бы между редкими знаменитостями через весь город.
TRIP_POOL_PER_DAY = 40
# И на город, даже если он на один день: рядом со стартом должно быть из чего выбрать.
TRIP_POOL_MIN = 120
# Ценность места падает с его номером в списке лучших мест города: вдвое — через столько мест на
# каждый день. Одной оценки мало: в мировом городе у сотен мест она почти как у главного, и ближние
# вытеснили бы его числом. Номер к тому же не зависит от того, в какой шкале считана известность.
TRIP_HALF_VALUE_PER_DAY = 6
# Ниже этой доли номер ценность не опускает: день из многих мест рядом лучше дня, проведённого в
# дороге к нескольким.
TRIP_LEAST_RANK_SHARE = 0.07
# Доля дня, которую не жалко на дорогу, но не больше стольких километров. Дальше дорога
# обесценивает места.
TRIP_TRAVEL_SHARE = 0.3
TRIP_COMFORT_KM = {Profile.foot: 10, Profile.car: 100}
# Длиннее дня не бывает ни ради чего, вместе с возвращением. До чего не дойти, того в плане нет.
TRIP_MAX_KM = {Profile.foot: 15, Profile.car: 180}
# Минуты дороги сверх этой доли, которые обесценивают лучшее место города.
TRIP_EXTRA_TRAVEL_MIN = 45
# Сколько лучших из непопавших в город мест пробуется поставить вместо выбранных.
TRIP_RETRIES = 10
TRIP_RETRY_ROUNDS = 3
# Из скольких лучших и из скольких ближайших мест выбирается место на интерес. Больше, чем городов:
# каждый сосед может занять по одному.
TRIP_INTEREST_CHOICES = 40
# Сколько раз пробуется иначе разделить места интересов между пересекающимися городами.
TRIP_SHARE_ATTEMPTS = 60
# Выдающееся место известно не ниже этого: статьи о нём есть на 13-30 языках, смотря что ещё о нём
# знают открытые источники. В посёлках и большинстве небольших городов таких мест нет.
OUTSTANDING_POPULARITY = 0.79
# И не теряется рядом с самым известным местом города: до единицы ему не хватает не больше чем
# вдвое против того. На шкале известности это вчетверо меньше языков.
OUTSTANDING_GAP = 2
# Сколько метров от более известного места до его части: до чего угодно и до экспоната музея.
SAME_PLACE_M = 70
EXHIBIT_M = 200
# Место с нечитаемым названием ставится, только пока занято меньше этой доли дня: полупустой день хуже,
# а ради последних минут оно не нужно.
TRIP_SPARSE_DAY_SHARE = 0.5
# Время начала каждого пункта округляется вверх до этого шага, минуты.
TIME_STEP_MIN = 5


@dataclass(frozen=True)
class Candidate:
    id: uuid.UUID
    lat: float
    lon: float
    category: str
    popularity: float
    visit_min: int
    # Название записано латиницей или кириллицей. Остальные места предлагаются, когда таких не хватило.
    readable: bool = True


@dataclass(frozen=True)
class Stop:
    candidate: Candidate
    # Минуты от начала дня до прихода на место.
    arrive_min: int
    travel_distance_m: float
    travel_duration_s: float


@dataclass(frozen=True)
class DayPlan:
    stops: list[Stop]
    distance_m: float
    # Полная длительность дня, включая возвращение к точке старта.
    duration_min: int
    # Возвращение к точке старта; у пустого дня — нули.
    return_distance_m: float = 0.0
    return_duration_s: float = 0.0


@dataclass(frozen=True)
class CityStay:
    """Город поездки: сколько дней в нём, откуда начинается день и какие места рядом."""

    center: tuple[float, float]
    # None — день начинается с первого места и заканчивается последним.
    start: tuple[float, float] | None
    days: int
    candidates: list[Candidate]


# День поездки, пока он собирается, — места в порядке обхода.
Tour = list[Candidate]
# Дорога между соседними точками дня: метры и секунды.
Leg = tuple[float, float]


def interest_score(candidate: Candidate, interests: set[str]) -> float:
    """Оценка места от 0 до 1: совпадение с интересами, взвешенное известностью."""
    weight = 1.0 if not interests or candidate.category in interests else OFF_INTEREST_WEIGHT
    return weight * (0.3 + 0.7 * candidate.popularity)


def _travel_min(a: tuple[float, float], b: tuple[float, float], profile: Profile) -> float:
    return estimate_travel(a[0], a[1], b[0], b[1], profile)[1] / 60


def _tour_minutes(start: tuple[float, float], order: list[Candidate], profile: Profile) -> float:
    """Суммарное время переездов по замкнутому маршруту старт → места → старт."""
    points = [start, *[(c.lat, c.lon) for c in order], start]
    return sum(_travel_min(a, b, profile) for a, b in pairwise(points))


def two_opt(
    start: tuple[float, float] | None,
    order: list[Candidate],
    profile: Profile,
    minutes: Callable[[list[Candidate]], float] | None = None,
) -> list[Candidate]:
    """Улучшает порядок обхода: разворачивает отрезки маршрута, пока это сокращает путь.
    `minutes` — своя функция времени в пути, если расстояния уже посчитаны."""
    tour_minutes = minutes or (lambda tour: _tour_minutes(start, tour, profile))
    best = list(order)
    best_cost = tour_minutes(best)
    improved = True
    while improved:
        improved = False
        for i in range(len(best) - 1):
            for j in range(i + 1, len(best)):
                candidate = best[:i] + best[i : j + 1][::-1] + best[j + 1 :]
                cost = tour_minutes(candidate)
                if cost < best_cost - 1e-9:
                    best, best_cost = candidate, cost
                    improved = True
    return best


def _pick_day(
    start: tuple[float, float],
    pool: list[Candidate],
    scores: dict[uuid.UUID, float],
    budget_min: float,
    profile: Profile,
) -> list[Candidate]:
    picked: list[Candidate] = []
    per_category: Counter[str] = Counter()
    position = start
    used_min = 0.0
    available = list(pool)

    while available:
        best: Candidate | None = None
        best_value = 0.0
        best_cost = 0.0
        for candidate in available:
            point = (candidate.lat, candidate.lon)
            go_min = _travel_min(position, point, profile)
            back_min = _travel_min(point, start, profile)
            if used_min + go_min + candidate.visit_min + back_min > budget_min:
                continue
            score = scores[candidate.id] * SAME_CATEGORY_DECAY ** per_category[candidate.category]
            # Квадрат оценки не даёт дешёвым по времени, но малоинтересным местам
            # вытеснять значимые. Время осмотра учитывается частично: это не потеря,
            # а цель поездки, в отличие от дороги.
            value = score**2 / (go_min + 0.3 * candidate.visit_min + 5)
            if value > best_value:
                best, best_value, best_cost = candidate, value, go_min + candidate.visit_min
        if best is None:
            break
        picked.append(best)
        per_category[best.category] += 1
        used_min += best_cost
        position = (best.lat, best.lon)
        available.remove(best)
    return picked


def day_points(start: tuple[float, float] | None, order: list[Candidate]) -> list[tuple[float, float]]:
    """Точки дня по порядку. Со стартом день начинается и заканчивается в нём."""
    ends = [start] if start and order else []
    return [*ends, *[(c.lat, c.lon) for c in order], *ends]


def estimated_legs(points: list[tuple[float, float]], profile: Profile) -> list[Leg]:
    return [estimate_travel(*a, *b, profile) for a, b in pairwise(points)]


def schedule(start: tuple[float, float] | None, order: list[Candidate], legs: list[Leg]) -> DayPlan:
    """Расписание дня по дороге между соседними точками `day_points`."""
    roads = iter(legs)
    stops: list[Stop] = []
    clock = 0.0
    distance_total = 0.0
    for candidate in order:
        distance_m, duration_s = next(roads) if start or stops else (0.0, 0.0)
        clock += duration_s / 60
        arrive = ceil(clock / TIME_STEP_MIN) * TIME_STEP_MIN
        stops.append(
            Stop(
                candidate=candidate,
                arrive_min=arrive,
                travel_distance_m=round(distance_m, 1),
                travel_duration_s=round(duration_s, 1),
            )
        )
        clock = arrive + candidate.visit_min
        distance_total += distance_m
    back_m = back_s = 0.0
    if order and start:
        back_m, back_s = next(roads)
        distance_total += back_m
        clock += back_s / 60
    return DayPlan(
        stops=stops,
        distance_m=round(distance_total, 1),
        duration_min=ceil(clock),
        return_distance_m=round(back_m, 1),
        return_duration_s=round(back_s, 1),
    )


def _schedule(start: tuple[float, float] | None, order: list[Candidate], profile: Profile) -> DayPlan:
    return schedule(start, order, estimated_legs(day_points(start, order), profile))


def build_plan(
    candidates: list[Candidate],
    interests: set[str],
    days: int,
    start: tuple[float, float],
    profile: Profile,
    pace: Pace,
) -> list[DayPlan]:
    """Раскладывает места по дням. Возвращает ровно `days` дней; день может оказаться пустым,
    если подходящих мест в досягаемости не осталось."""
    budget_min = DAY_BUDGET_MIN[pace]
    scores = {c.id: interest_score(c, interests) for c in candidates}
    pool = sorted(candidates, key=lambda c: scores[c.id], reverse=True)[: days * POOL_PER_DAY]

    plan: list[DayPlan] = []
    for _ in range(days):
        picked = _pick_day(start, pool, scores, budget_min, profile)
        taken = {c.id for c in picked}
        pool = [c for c in pool if c.id not in taken]
        plan.append(_schedule(start, two_opt(start, picked, profile), profile))
    return plan


def without_places(
    day: DayPlan, gone: set[uuid.UUID], start: tuple[float, float] | None, profile: Profile
) -> DayPlan:
    """День без этих мест: порядок остальных прежний, время и дорога посчитаны заново."""
    if not any(stop.candidate.id in gone for stop in day.stops):
        return day
    return _schedule(start, [s.candidate for s in day.stops if s.candidate.id not in gone], profile)


def least_needed(
    trip: list[list[DayPlan]],
    city: int,
    day: int,
    stays: list[CityStay],
    interests: Collection[str],
    requested: Collection[uuid.UUID],
) -> Candidate:
    """От какого места отказаться, когда день не помещается в отведённое время: от последнего из
    необязательных. Главные места города, единственное место на интерес и тем более выбранное
    пользователем уступают, только когда других в этом дне не осталось."""
    by_popularity = sorted(stays[city].candidates, key=lambda c: c.popularity, reverse=True)
    main = {c.id for c in by_popularity[: stays[city].days]}
    categories = Counter(stop.candidate.category for plan in trip[city] for stop in plan.stops)

    def need(place: Candidate) -> int:
        if place.id in requested:
            return 3
        if place.category in interests and categories[place.category] == 1:
            return 2
        return 1 if place.id in main else 0

    # Из одинаково нужных `min` берёт первое, поэтому порядок обратный.
    return min((stop.candidate for stop in reversed(trip[city][day].stops)), key=need)


def find_outstanding(stays: list[CityStay], planned: set[uuid.UUID]) -> list[list[Candidate]]:
    """Выдающиеся места каждого города, которых нет в плане, от самых известных. Место, общее для
    нескольких городов, достаётся ближайшему. Нечитаемое название предлагается, когда других нет."""
    owners: dict[uuid.UUID, tuple[float, int]] = {}
    cities = [_outstanding(stay.candidates) for stay in stays]
    for index, (stay, places) in enumerate(zip(stays, cities, strict=True)):
        for c in places:
            mine = (_distance(stay.center, c), index)
            owners[c.id] = min(owners.get(c.id, mine), mine)
    free = [
        [c for c in places if c.id not in planned and owners[c.id][1] == index]
        for index, places in enumerate(cities)
    ]
    return [[c for c in places if c.readable] or places for places in free]


def _outstanding(candidates: list[Candidate]) -> list[Candidate]:
    known = [c for c in candidates if c.popularity >= OUTSTANDING_POPULARITY]
    known.sort(key=lambda c: c.popularity, reverse=True)
    found = [c for c in known if 1 - c.popularity <= OUTSTANDING_GAP * (1 - known[0].popularity)]
    return [c for n, c in enumerate(found) if not any(_is_part(c, other) for other in found[:n])]


def _is_part(place: Candidate, known: Candidate) -> bool:
    """Место — часть этого более известного: пирамида Лувра или экспонат в нём."""
    is_exhibit = known.category == "museum" and place.category in ("monument", "art")
    distance_m = haversine_m(place.lat, place.lon, known.lat, known.lon)
    return distance_m <= (EXHIBIT_M if is_exhibit else SAME_PLACE_M)


def build_trip(
    stays: list[CityStay],
    interests: set[str],
    profile: Profile,
    pace: Pace,
    requested: Collection[uuid.UUID] = (),
) -> list[list[DayPlan]]:
    """План поездки: для каждого города — его дни. Место встречается в поездке один раз.

    Сначала ставятся места `requested`, которые выбрал сам пользователь, — все, что помещаются.
    Остальное подбирается вокруг них:

    1. Во всех городах выбирается по месту на каждый интерес — раньше остального, иначе известные
       места заняли бы всё время, а соседний город забрал бы у этого единственный пляж.
    2. Дни города заполняются сообща: каждый раз берётся лучшее по отношению ценности к времени.
    3. Лучшие из непопавших мест пробуются вместо выбранных: место в стороне проигрывает мелочи
       рядом, пока оценивается само по себе, но вместе с соседями может стоить целого дня.
    """
    return _TripBuilder(stays, interests, profile, DAY_BUDGET_MIN[pace], requested).build()


Point = tuple[float, float]


class _Pool:
    """Места, из которых выбирают, и время пути до каждого от любой точки. Счёт по векторам
    на сфере даёт то же, что `estimate_travel`, но в несколько раз быстрее."""

    def __init__(self, places: list[Candidate], profile: Profile) -> None:
        self.places = places
        self._vectors = [self._vector((c.lat, c.lon)) for c in places]
        self._factor = 2 * EARTH_RADIUS_M * DETOUR_FACTOR / (SPEED_KMH[profile] * 1000 / 60)
        self._rows: dict[Point, list[float]] = {}

    @staticmethod
    def _vector(point: Point) -> tuple[float, float, float]:
        lat, lon = radians(point[0]), radians(point[1])
        # Половинная длина: хорда между такими точками — сразу синус половины угла.
        return cos(lat) * cos(lon) / 2, cos(lat) * sin(lon) / 2, sin(lat) / 2

    def minutes_from(self, point: Point) -> list[float]:
        if point not in self._rows:
            origin, factor = self._vector(point), self._factor
            self._rows[point] = [factor * asin(min(1.0, dist(origin, v))) for v in self._vectors]
        return self._rows[point]


class _City:
    """Город поездки во время подбора."""

    def __init__(self, stay: CityStay) -> None:
        self.center, self.start, self.days = stay.center, stay.start, stay.days
        # Места, до которых можно добраться, осмотреть и вернуться за день, от лучшего к худшему.
        self.places: list[Candidate] = []
        # Чем ценнее место, тем раньше оно попадёт в план и тем труднее его вытеснить.
        self.values: dict[uuid.UUID, float] = {}
        # Из чего выбирается место на каждый интерес.
        self.choices: dict[str, _Pool] = {}
        # Дни, в которых стоят только места, выбранные пользователем.
        self.requested: list[Tour] = [[] for _ in range(stay.days)]


class _TripBuilder:
    def __init__(
        self,
        stays: list[CityStay],
        interests: set[str],
        profile: Profile,
        budget_min: float,
        requested: Collection[uuid.UUID],
    ) -> None:
        # Порядок множества строк меняется от запуска к запуску, а план должен быть одинаковым.
        self.interests = sorted(interests)
        self.profile = profile
        self.budget_min = budget_min
        min_per_km = 60 / SPEED_KMH[profile]
        self.max_travel_min = TRIP_MAX_KM[profile] * min_per_km
        self.comfort_min = min(budget_min * TRIP_TRAVEL_SHARE, TRIP_COMFORT_KM[profile] * min_per_km)
        self.taken: set[uuid.UUID] = set()
        # Главные места городов и выбранные пользователем: другим они не уступают.
        self.main: set[uuid.UUID] = set()
        self.legs: dict[tuple[Point, Point], float] = {}
        self.cities = [self._city(stay, interests) for stay in stays]
        if requested:
            self._place_requested(set(requested))

    def _city(self, stay: CityStay, interests: set[str]) -> _City:
        city = _City(stay)
        scores = {c.id: interest_score(c, interests) for c in stay.candidates}
        city.places = sorted(
            (c for c in stay.candidates if self._fits(city, [c])),
            key=lambda c: (c.readable, scores[c.id]),
            reverse=True,
        )
        half, least = city.days * TRIP_HALF_VALUE_PER_DAY, TRIP_LEAST_RANK_SHARE
        top = scores[city.places[0].id] if city.places else 1.0
        city.values = {
            c.id: scores[c.id] / top * (least + (1 - least) / (1 + n / half))
            for n, c in enumerate(city.places)
        }
        for interest in self.interests:
            if same := [c for c in city.places if c.category == interest]:
                quickest = sorted(
                    same,
                    key=lambda c: (not c.readable, self._minutes(city, [c]) + self._opening(city, c)),
                )
                choices = same[:TRIP_INTEREST_CHOICES] + quickest[:TRIP_INTEREST_CHOICES]
                # Словарь убирает повторы и сохраняет порядок.
                city.choices[interest] = _Pool(list(dict.fromkeys(choices)), self.profile)
        return city

    def build(self) -> list[list[DayPlan]]:
        trip = self._cover_all_interests()
        # Место на пересечении кругов достаётся ближайшему городу, а соседний берёт его, только
        # если своих мест не хватило: иначе к приезду в город там было бы уже нечего смотреть.
        home = self._home_distances()
        for city, tours in zip(self.cities, trip, strict=True):
            self._place_main(city, tours, home)
        # Места с нечитаемым названием идут последними и только в полупустые дни.
        for own_only, readable in ((True, True), (False, True), (False, False)):
            for city, tours in zip(self.cities, trip, strict=True):
                free = [
                    c
                    for c in city.places
                    if c.id not in self.taken
                    and c.readable == readable
                    and (not own_only or self._is_own(city, c, home))
                ]
                pool = _Pool(free[: max(city.days * TRIP_POOL_PER_DAY, TRIP_POOL_MIN)], self.profile)
                self._fill(city, tours, pool, sparse_only=not readable)
                if own_only:
                    self._improve(city, tours, pool)
        return [
            [_schedule(city.start, tour, self.profile) for tour in tours]
            for city, tours in zip(self.cities, trip, strict=True)
        ]

    def _place_requested(self, requested: set[uuid.UUID]) -> None:
        """Ставит места, выбранные пользователем, в ближайший город, где они помещаются."""
        places = {c.id: c for city in self.cities for c in city.places if c.id in requested}
        # Когда помещаются не все, их число зависит от порядка: пробуются долгие и быстрые вперёд.
        slowest = sorted(places.values(), key=lambda c: (c.visit_min, c.id), reverse=True)
        best: list[list[Tour]] = []
        for order in (slowest, slowest[::-1]):
            trip: list[list[Tour]] = [[[] for _ in range(city.days)] for city in self.cities]
            for place in order:
                nearest = sorted(
                    (_distance(city.center, place), index)
                    for index, city in enumerate(self.cities)
                    if place in city.places
                )
                any(self._put(self.cities[index], trip[index], place) for _, index in nearest)
            if len(_ids(sum(trip, []))) > len(_ids(sum(best, []))):
                best = trip
        for city, tours in zip(self.cities, best, strict=False):
            # Заполненные дни стоят впереди пустых.
            city.requested = sorted(tours, key=lambda tour: not tour)
            self.main |= _ids(tours)

    def _put(self, city: _City, tours: list[Tour], place: Candidate) -> bool:
        """Ставит место в день, где оно меньше всего удлинит дорогу. False — ни в один не помещается."""
        for day in sorted(range(city.days), key=lambda day: self._insertion(city, tours[day], place)[0]):
            if extended := self._extend(city, tours[day], place):
                tours[day] = extended
                return True
        return False

    def _home_distances(self) -> dict[uuid.UUID, float]:
        """Расстояние от места до ближайшего из городов, где оно подходит."""
        home: dict[uuid.UUID, float] = {}
        for city in self.cities:
            for c in city.places:
                home[c.id] = min(home.get(c.id, float("inf")), _distance(city.center, c))
        return home

    def _is_own(self, city: _City, place: Candidate, home: dict[uuid.UUID, float]) -> bool:
        return _distance(city.center, place) <= home[place.id] + 1

    def _place_main(self, city: _City, tours: list[Tour], home: dict[uuid.UUID, float]) -> None:
        """Ставит лучшие места города раньше остальных: на одно меньше, чем дней. Единственный день
        решает общий подбор, иначе он мог бы уйти на одну дорогу."""
        own = [c for c in city.places if self._is_own(city, c, home)]
        # При узких интересах лучшей бывает и мелочь нужной категории: ради неё дни не строятся.
        famous = sorted(own, key=lambda c: c.popularity, reverse=True)[: city.days * TRIP_HALF_VALUE_PER_DAY]
        for place in own[: city.days - 1]:
            if place not in famous:
                continue
            if place.id not in self.taken and self._put(city, tours, place):
                self.taken.add(place.id)
            if place.id in _ids(tours):
                self.main.add(place.id)

    # Интересы.

    def _cover_all_interests(self) -> list[list[Tour]]:
        reserved = self._reserve_scarce()
        trip: list[list[Tour]] = []
        for index in range(len(self.cities)):
            blocked = self.taken | {place for place, owner in reserved.items() if owner > index}
            trip.append(self._cover_interests(index, blocked))
            self.taken |= _ids(trip[index])
        if len(self.cities) > 1:
            self._share_interests(trip)
        return trip

    def _share_interests(self, trip: list[list[Tour]]) -> None:
        """Исправляет распределение между городами: придержанное место могло не поместиться в день
        вместе с остальными, а соседу его не хватило. Город без интереса выбирает заново — сначала
        из свободных мест, затем вперёд соседа, у которого нужное место стоит в плане."""
        # Меньше всего пропущенных интересов бывает, когда город выбирает один.
        alone = [
            len(self._missing(city.places, self._cover_interests(index, set())))
            if self._missing(city.places, trip[index])
            else 0
            for index, city in enumerate(self.cities)
        ]
        left = TRIP_SHARE_ATTEMPTS
        improved = True
        while improved:
            improved = False
            for index, city in enumerate(self.cities):
                missing = self._missing(city.places, trip[index])
                if len(missing) <= alone[index]:
                    continue
                wanted = {c.id for c in city.places if c.category in missing}
                ours = {c.id for c in city.places}
                attempts: list[tuple[list[int], set[uuid.UUID]]] = [([index], set())]
                for neighbour, tours in enumerate(trip):
                    # Мешать может и место другого интереса: с ним день сложился бы короче.
                    if neighbour != index and (held := ours & _ids(tours)):
                        attempts += [
                            ([index, neighbour], set()),
                            ([neighbour, index], wanted),
                            ([neighbour, index], held),
                        ]
                for order, spared in attempts[:left]:
                    left -= 1
                    if self._cover_again(trip, order, spared):
                        improved = True
                        break

    def _cover_again(self, trip: list[list[Tour]], group: list[int], spared: set[uuid.UUID]) -> bool:
        """Подбирает интересы городам заново в этом порядке; первый обходится без мест `spared`.
        False — интересов без места не убавилось, и всё осталось как было."""
        before = sum(len(self._missing(self.cities[i].places, trip[i])) for i in group)
        taken = self.taken - set().union(*(_ids(trip[i]) for i in group))
        changed: dict[int, list[Tour]] = {}
        for i in group:
            changed[i] = self._cover_interests(i, taken | spared if i == group[0] else taken)
            taken = taken | _ids(changed[i])
        if sum(len(self._missing(self.cities[i].places, tours)) for i, tours in changed.items()) >= before:
            return False
        for i, tours in changed.items():
            trip[i] = tours
        self.taken = taken
        return True

    def _reserve_scarce(self) -> dict[uuid.UUID, int]:
        """Придерживает для городов места редких интересов: {место: номер города}.

        Каждый город берёт на интерес одно место, поэтому без него может остаться только город,
        у которого подходящих мест меньше, чем городов. Для таких места распределяются
        паросочетанием, чтобы без интереса осталось как можно меньше городов.
        """
        reserved: dict[uuid.UUID, int] = {}
        for interest in self.interests:
            scarce: dict[int, list[uuid.UUID]] = {}
            for index, city in enumerate(self.cities):
                # С конца: менее известное придерживается, лучшее остаётся доступным всем.
                options = [
                    c.id for c in reversed(city.places) if c.category == interest and c.id not in self.main
                ]
                if any(c.category == interest for tour in city.requested for c in tour):
                    continue
                if 0 < len(options) < len(self.cities):
                    scarce[index] = options

            owners: dict[uuid.UUID, int] = {}
            for index in scarce:
                _match(index, scarce, owners, set())
            reserved |= owners
        return reserved

    def _cover_interests(self, index: int, blocked: set[uuid.UUID]) -> list[Tour]:
        """Дни города, где на каждый интерес стоит одно место, если его удалось вместить."""
        city = self.cities[index]
        # Места, выбранные пользователем, стоят всегда: их не займёт сосед, а интерес они покрывают.
        blocked = blocked | self.main
        chosen = {c.category for tour in city.requested for c in tour}
        available = {
            interest: [c for c in pool.places if c.id not in blocked]
            for interest, pool in city.choices.items()
            if interest not in chosen
        }
        places = [c for same in available.values() for c in same]
        # Сколько времени интерес займёт самое меньшее, если посвятить ему отдельный день.
        needed = {
            interest: min(self._minutes(city, [c]) for c in same)
            for interest, same in available.items()
            if same
        }
        hardest_first = sorted(needed, key=lambda interest: -needed[interest])

        # Сначала — лучшие места. Если с ними помещаются не все интересы, ищутся самые быстрые,
        # и каждому непоместившемуся даётся попытка встать первым.
        best = self._place_interests(index, hardest_first, self._worth_the_time, blocked)
        attempts = [hardest_first, hardest_first[::-1]]
        tried: set[str] = set()
        # Больше интересов, чем вмещает время одних только осмотров, не разместить никак.
        shortest = sorted(min(c.visit_min for c in available[interest]) for interest in needed)
        limit = sum(spent <= city.days * self.budget_min for spent in accumulate(shortest))
        while attempts and len(missing := self._missing(places, best)) > len(needed) - limit:
            tours = self._place_interests(index, attempts.pop(0), _quickness, blocked)
            still_missing = self._missing(places, tours)
            if len(still_missing) < len(missing):
                best = tours
            for interest in still_missing:
                if interest not in tried:
                    tried.add(interest)
                    rest = [other for other in reversed(hardest_first) if other != interest]
                    attempts.append([interest, *rest])
        return best

    def _place_interests(
        self,
        index: int,
        order: list[str],
        value: Callable[[_City, Candidate, float, float], float],
        blocked: set[uuid.UUID],
    ) -> list[Tour]:
        city = self.cities[index]
        tours = list(city.requested)
        for interest in order:
            pool = city.choices[interest]
            found = [
                (value(city, pool.places[i], extra_min, max(extra_min - spare_min, 0)), day, pool.places[i])
                # Пустые дни одинаковы, достаточно первого.
                for day in range(min(city.days, sum(map(bool, tours)) + 1))
                for spare_min in [self._spare(city, tours[day])]
                for i, extra_min in self._detours(city, tours[day], pool, blocked)
            ]
            found.sort(key=lambda option: (option[2].readable, option[0]), reverse=True)
            for _, day, place in found:
                if extended := self._extend(city, tours[day], place):
                    tours[day] = extended
                    break
            # Заполненные дни стоят впереди пустых.
            tours.sort(key=lambda tour: not tour)
        return tours

    def _missing(self, places: list[Candidate], tours: list[Tour]) -> list[str]:
        """Интересы, для которых места есть, но в днях города их нет."""
        available = {c.category for c in places}
        covered = {c.category for tour in tours for c in tour}
        return [i for i in self.interests if i in available and i not in covered]

    # Остальные места.

    def _fill(
        self,
        city: _City,
        tours: list[Tour],
        pool: _Pool,
        days: list[int] | None = None,
        sparse_only: bool = False,
    ) -> None:
        """Дополняет дни лучшими из свободных мест, пока хватает времени, а с `sparse_only` — пока
        день полупуст."""

        def ranked_for(tour: Tour) -> list[tuple[float, int]]:
            if sparse_only and self._minutes(city, tour) >= self.budget_min * TRIP_SPARSE_DAY_SHARE:
                return []
            return self._ranked(city, tour, pool)

        options = {day: ranked_for(tours[day]) for day in days or range(city.days)}
        while True:
            best: tuple[float, int, Tour] | None = None
            for day, ranked in options.items():
                while ranked and (best is None or ranked[-1][0] > best[0]):
                    value, i = ranked[-1]
                    place = pool.places[i]
                    if place.id not in self.taken and (extended := self._extend(city, tours[day], place)):
                        best = value, day, extended
                        break
                    ranked.pop()
            if best is None:
                return
            _, day, extended = best
            self.taken |= {c.id for c in extended}
            tours[day] = extended
            options[day] = ranked_for(extended)

    def _ranked(self, city: _City, tour: Tour, pool: _Pool) -> list[tuple[float, int]]:
        """Места, которые можно добавить в день, от худшего к лучшему: (ценность за время, номер)."""
        repeats = Counter(c.category for c in tour)
        spare_min = self._spare(city, tour)
        ranked = []
        for i, extra_min in self._detours(city, tour, pool, self.taken):
            place = pool.places[i]
            decay = SAME_CATEGORY_DECAY ** (2 * repeats[place.category])
            over_min = max(extra_min - spare_min, 0)
            # Первое место дня берётся и далеко, но в общих пределах: иначе день у отеля на отшибе
            # остался бы пустым.
            if tour and city.values[place.id] * decay <= over_min / TRIP_EXTRA_TRAVEL_MIN:
                continue
            ranked.append((self._worth_the_time(city, place, extra_min, over_min) * decay, -i))
        ranked.sort()
        return [(value, -i) for value, i in ranked]

    def _improve(self, city: _City, tours: list[Tour], pool: _Pool) -> None:
        """Пробует поставить лучшие из непопавших мест: вместо слабых соседей в ближайшие дни либо
        основой худшего дня, который вокруг них собирается заново."""
        for _ in range(TRIP_RETRY_ROUNDS):
            improved = False
            left_out = [c for c in pool.places if c.id not in self.taken]
            for place in left_out[:TRIP_RETRIES]:
                if place.id not in self.taken and self._make_room(city, tours, pool, place):
                    improved = True
            if not improved:
                return

    def _make_room(self, city: _City, tours: list[Tour], pool: _Pool, place: Candidate) -> bool:
        by_detour = sorted(range(city.days), key=lambda day: self._insertion(city, tours[day], place)[0])
        by_worth = sorted(range(city.days), key=lambda day: self._worth(city, tours[day]))
        attempts = [(day, False) for day in by_detour[:2]] + [(day, True) for day in by_worth[:2]]
        taken = self.taken
        best_gain, best = 1e-6, None
        for day, afresh in attempts:
            old = tours[day]
            needed = self._irreplaceable(city, tours, day, place)
            changed = self._around(city, [] if afresh else old, place, needed)
            if changed is None:
                continue
            self.taken = (taken - {c.id for c in old}) | {c.id for c in changed}
            trial = {day: changed}
            self._fill(city, trial, pool, [day])
            gain = self._worth(city, trial[day]) - self._worth(city, old)
            if gain > best_gain:
                best_gain, best = gain, (day, trial[day])
        self.taken = taken
        if best is None:
            return False
        day, tour = best
        self.taken = (taken - {c.id for c in tours[day]}) | {c.id for c in tour}
        tours[day] = tour
        # Освободившиеся места могут пригодиться в других днях.
        self._fill(city, tours, pool)
        return True

    def _irreplaceable(self, city: _City, tours: list[Tour], day: int, place: Candidate) -> list[Candidate]:
        """Главные места дня и те, без которых город останется без интереса."""
        elsewhere = {c.category for other, tour in enumerate(tours) if other != day for c in tour}
        elsewhere.add(place.category)
        needed: dict[str, Candidate] = {}
        for c in sorted(tours[day], key=lambda c: -city.values[c.id]):
            if c.category in self.interests and c.category not in elsewhere:
                needed.setdefault(c.category, c)
        return [c for c in tours[day] if c.id in self.main or needed.get(c.category) is c]

    def _around(self, city: _City, tour: Tour, place: Candidate, needed: list[Candidate]) -> Tour | None:
        """День с этим местом: наименее ценные за своё время уступают ему, пока он не поместится."""
        changed = [*needed, place] if not tour else self._insertion(city, tour, place)[1]
        while not self._fits(city, changed):
            spare = [c for c in changed if c is not place and c not in needed]
            if not spare:
                return None
            total = self._travel(city, changed)

            def price(c: Candidate, tour: Tour = changed, total: float = total) -> float:
                saved = total - self._travel(city, [other for other in tour if other is not c])
                return city.values[c.id] / (saved + c.visit_min)

            weakest = min(spare, key=price)
            changed = [c for c in changed if c is not weakest]
        return self._shortened(city, changed)

    def _worth(self, city: _City, tour: Tour) -> float:
        """Ценность дня: сумма ценностей мест со скидкой за повтор категории и за долгую дорогу."""
        repeats: Counter[str] = Counter()
        total = 0.0
        for value, category in sorted(((city.values[c.id], c.category) for c in tour), reverse=True):
            total += value * SAME_CATEGORY_DECAY ** (2 * repeats[category])
            repeats[category] += 1
        return total - max(self._effort(city, tour) - self.comfort_min, 0) / TRIP_EXTRA_TRAVEL_MIN

    def _worth_the_time(self, city: _City, place: Candidate, extra_min: float, over_min: float) -> float:
        return city.values[place.id] / (extra_min + 2 * over_min + place.visit_min + 5)

    def _spare(self, city: _City, tour: Tour) -> float:
        """Сколько ещё минут дороги для этого дня не жалко. Всё сверх них обесценивает места."""
        return max(self.comfort_min - self._effort(city, tour), 0)

    # День: дорога и время.

    def _detours(
        self, city: _City, tour: Tour, pool: _Pool, excluded: set[uuid.UUID]
    ) -> list[tuple[int, float]]:
        """Места, на которые хватает времени: (номер, на сколько минут удлинится дорога)."""
        points = _points(city, tour)
        travel_min = self._travel(city, tour)
        left_min = self.budget_min - travel_min - sum(c.visit_min for c in tour)
        left_travel_min = self.max_travel_min - travel_min
        fitting = [i for i, c in enumerate(pool.places) if c.visit_min <= left_min and c.id not in excluded]
        if not points:
            # Дороги до первого места нет, но начинать лучше ближе к центру: см. `_opening`.
            from_center = pool.minutes_from(city.center)
            return [(i, 2 * from_center[i]) for i in fitting]
        by_leg = []
        for a, b in pairwise(points):
            leg, from_a, from_b = self._leg(a, b), pool.minutes_from(a), pool.minutes_from(b)
            by_leg.append([from_a[i] + from_b[i] - leg for i in fitting])
        if city.start is None:
            by_leg += [[pool.minutes_from(end)[i] for i in fitting] for end in (points[0], points[-1])]
        shortest = map(min, *by_leg) if len(by_leg) > 1 else by_leg[0]
        return [
            (i, max(extra_min, 0.0))
            for i, extra_min in zip(fitting, shortest, strict=True)
            if extra_min <= left_travel_min and extra_min + pool.places[i].visit_min <= left_min
        ]

    def _insertion(self, city: _City, tour: Tour, place: Candidate) -> tuple[float, Tour]:
        """Самая короткая вставка места в день: (на сколько минут дольше дорога, новый порядок)."""
        points, point = _points(city, tour), (place.lat, place.lon)
        if not points:
            return self._opening(city, place), [place]
        options = [
            (self._leg(a, point) + self._leg(point, b) - self._leg(a, b), i)
            for i, (a, b) in enumerate(pairwise(points), start=0 if city.start else 1)
        ]
        if city.start is None:
            options += [(self._leg(point, points[0]), 0), (self._leg(points[-1], point), len(tour))]
        extra_min, position = min(options)
        return extra_min, [*tour[:position], place, *tour[position:]]

    def _opening(self, city: _City, place: Candidate) -> float:
        """Во что обходится начать день с этого места, когда старта нет, — дорога от центра и обратно.
        В расписание она не входит, но без неё дни разъезжались бы по краям города, а соседние
        знаменитости попадали бы в разные дни."""
        return 0.0 if city.start else 2 * self._leg(city.center, (place.lat, place.lon))

    def _effort(self, city: _City, tour: Tour) -> float:
        """Дорога дня, когда решается, не далеко ли он уходит: вместе с `_opening` ближайшего места."""
        return self._travel(city, tour) + min((self._opening(city, c) for c in tour), default=0.0)

    def _extend(self, city: _City, tour: Tour, place: Candidate) -> Tour | None:
        """День с добавленным местом либо None, если оно не помещается. Округление времени прихода
        тоже занимает минуты, поэтому проверяется готовое расписание."""
        extended = self._insertion(city, tour, place)[1]
        return self._shortened(city, extended) if self._fits(city, extended) else None

    def _shortened(self, city: _City, tour: Tour) -> Tour:
        shorter = two_opt(city.start, tour, self.profile, lambda order: self._travel(city, order))
        return shorter if self._fits(city, shorter) else tour

    def _leg(self, a: Point, b: Point) -> float:
        if (a, b) not in self.legs:
            self.legs[a, b] = _travel_min(a, b, self.profile)
        return self.legs[a, b]

    def _travel(self, city: _City, tour: Tour) -> float:
        return sum(self._leg(a, b) for a, b in pairwise(_points(city, tour)))

    def _minutes(self, city: _City, tour: Tour) -> int:
        """Длительность дня — та же, что в `_schedule`, но без сборки расписания."""
        clock = 0.0
        position = city.start
        for place in tour:
            point = (place.lat, place.lon)
            travel_min = self._leg(position, point) if position else 0.0
            clock = ceil((clock + travel_min) / TIME_STEP_MIN) * TIME_STEP_MIN + place.visit_min
            position = point
        return ceil(clock + (self._leg(position, city.start) if position and city.start else 0.0))

    def _fits(self, city: _City, tour: Tour) -> bool:
        return (
            self._travel(city, tour) <= self.max_travel_min and self._minutes(city, tour) <= self.budget_min
        )


def _points(city: _City, tour: Tour) -> list[Point]:
    ends = [city.start] if city.start else []
    return [*ends, *[(c.lat, c.lon) for c in tour], *ends]


def _ids(tours: list[Tour]) -> set[uuid.UUID]:
    return {c.id for tour in tours for c in tour}


def _quickness(_city: _City, place: Candidate, extra_min: float, _over_min: float) -> float:
    return -(extra_min + place.visit_min)


def _distance(center: Point, candidate: Candidate) -> float:
    return haversine_m(*center, candidate.lat, candidate.lon)


def _match(
    index: int, options: dict[int, list[uuid.UUID]], owners: dict[uuid.UUID, int], visited: set[uuid.UUID]
) -> bool:
    """Шаг поиска наибольшего паросочетания: место городу, при надобности передвинув соседей."""
    for place in options[index]:
        if place in visited:
            continue
        visited.add(place)
        if place not in owners or _match(owners[place], options, owners, visited):
            owners[place] = index
            return True
    return False
