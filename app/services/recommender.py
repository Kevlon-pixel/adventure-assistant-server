"""Генерация предварительного маршрута по интересам, длительности поездки и расстояниям.

Задача — разновидность «задачи ориентирования»: из множества мест с разной ценностью
выбрать и упорядочить те, что укладываются в дневной бюджет времени. Точное решение
NP-трудно, поэтому используется жадная эвристика с последующим улучшением порядка:

1. каждому месту считается оценка по совпадению с интересами и известности;
2. день заполняется жадно: берётся место с лучшим отношением оценки к затратам времени,
   пока хватает бюджета с учётом дороги обратно к точке старта;
3. порядок посещения внутри дня улучшается перестановками 2-opt.

Модуль не знает о базе и HTTP — это чистые функции, их легко проверять тестами.
"""

import uuid
from collections import Counter
from dataclasses import dataclass
from itertools import pairwise
from math import ceil

from app.core.types import Pace, Profile
from app.services.geo import estimate_travel

# Бюджет активного времени в день (осмотр плюс переезды), минуты.
DAY_BUDGET_MIN = {Pace.relaxed: 300, Pace.normal: 420, Pace.intense: 540}

# Место вне интересов не исключается, а сильно штрафуется: иначе при узких интересах
# день останется пустым, хотя рядом есть знаковые объекты.
OFF_INTEREST_WEIGHT = 0.15
# Каждое следующее место той же категории за день ценится ниже — план получается разнообразнее.
SAME_CATEGORY_DECAY = 0.8
# Сколько кандидатов на день оставлять после отбора по оценке.
POOL_PER_DAY = 15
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


def two_opt(start: tuple[float, float], order: list[Candidate], profile: Profile) -> list[Candidate]:
    """Улучшает порядок обхода: разворачивает отрезки маршрута, пока это сокращает путь."""
    best = list(order)
    best_cost = _tour_minutes(start, best, profile)
    improved = True
    while improved:
        improved = False
        for i in range(len(best) - 1):
            for j in range(i + 1, len(best)):
                candidate = best[:i] + best[i : j + 1][::-1] + best[j + 1 :]
                cost = _tour_minutes(start, candidate, profile)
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


def _schedule(start: tuple[float, float], order: list[Candidate], profile: Profile) -> DayPlan:
    stops: list[Stop] = []
    clock = 0.0
    distance_total = 0.0
    position = start
    for candidate in order:
        point = (candidate.lat, candidate.lon)
        distance_m, duration_s = estimate_travel(*position, *point, profile)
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
        position = point
    if order:
        back_m, back_s = estimate_travel(*position, *start, profile)
        distance_total += back_m
        clock += back_s / 60
    return DayPlan(stops=stops, distance_m=round(distance_total, 1), duration_min=ceil(clock))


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
