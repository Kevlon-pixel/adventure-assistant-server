import uuid
from itertools import pairwise

from app.core.types import Pace, Profile
from app.services.recommender import (
    DAY_BUDGET_MIN,
    Candidate,
    _tour_minutes,
    build_plan,
    interest_score,
    two_opt,
)

START = (54.7065, 20.5120)


def candidate(lat, lon, category="museum", popularity=0.5, visit_min=60) -> Candidate:
    return Candidate(uuid.uuid4(), lat, lon, category, popularity, visit_min)


def grid(n: int, step: float = 0.004, **kwargs) -> list[Candidate]:
    """Места квадратной сеткой вокруг точки старта, шаг около 400 м."""
    side = int(n**0.5) + 1
    return [
        candidate(START[0] + (i // side - side / 2) * step, START[1] + (i % side - side / 2) * step, **kwargs)
        for i in range(n)
    ]


def test_interest_score_prefers_matching_and_popular():
    museum = candidate(0, 0, "museum", popularity=0.5)
    park = candidate(0, 0, "park", popularity=0.5)
    famous_park = candidate(0, 0, "park", popularity=1.0)
    assert interest_score(museum, {"museum"}) > interest_score(park, {"museum"})
    assert interest_score(famous_park, {"park"}) > interest_score(park, {"park"})
    # Без интересов все категории равноправны.
    assert interest_score(museum, set()) == interest_score(park, set())


def test_each_day_fits_budget_and_places_do_not_repeat():
    plan = build_plan(grid(60), set(), days=3, start=START, profile=Profile.foot, pace=Pace.normal)
    assert len(plan) == 3
    seen = set()
    for day in plan:
        assert day.stops
        assert day.duration_min <= DAY_BUDGET_MIN[Pace.normal] + 5 * len(
            day.stops
        )  # запас на округление времени
        ids = {stop.candidate.id for stop in day.stops}
        assert not ids & seen
        seen |= ids


def test_schedule_is_consistent():
    plan = build_plan(grid(20), set(), days=1, start=START, profile=Profile.foot, pace=Pace.normal)
    stops = plan[0].stops
    for previous, current in pairwise(stops):
        earliest = previous.arrive_min + previous.candidate.visit_min + current.travel_duration_s / 60
        assert current.arrive_min >= earliest
        assert current.arrive_min - earliest < 5
        assert current.arrive_min % 5 == 0


def test_pace_changes_amount_of_stops():
    places = grid(60)
    relaxed = build_plan(places, set(), days=1, start=START, profile=Profile.foot, pace=Pace.relaxed)
    intense = build_plan(places, set(), days=1, start=START, profile=Profile.foot, pace=Pace.intense)
    assert len(intense[0].stops) > len(relaxed[0].stops)


def test_interests_drive_selection():
    museums = grid(12, category="museum")
    parks = grid(12, step=0.0041, category="park")
    plan = build_plan(museums + parks, {"park"}, days=1, start=START, profile=Profile.foot, pace=Pace.normal)
    categories = [stop.candidate.category for stop in plan[0].stops]
    assert categories.count("park") > categories.count("museum")


def test_far_places_are_left_for_car():
    # Светлогорск — около 35 км от Калининграда.
    far = [candidate(54.9439, 20.1514, popularity=1.0)]
    on_foot = build_plan(far, set(), days=1, start=START, profile=Profile.foot, pace=Pace.intense)
    by_car = build_plan(far, set(), days=1, start=START, profile=Profile.car, pace=Pace.normal)
    assert on_foot[0].stops == []
    assert len(by_car[0].stops) == 1


def test_no_candidates_gives_empty_days():
    plan = build_plan([], {"museum"}, days=2, start=START, profile=Profile.foot, pace=Pace.normal)
    assert [day.stops for day in plan] == [[], []]
    assert all(day.duration_min == 0 and day.distance_m == 0 for day in plan)


def test_two_opt_untangles_route():
    # Точки на одной линии, заданные вперемешку: оптимальный обход — подряд.
    line = [candidate(START[0], START[1] + 0.01 * k) for k in (3, 1, 4, 2)]
    improved = two_opt(START, line, Profile.foot)
    assert _tour_minutes(START, improved, Profile.foot) < _tour_minutes(START, line, Profile.foot)
    lons = [c.lon for c in improved]
    assert lons == sorted(lons) or lons == sorted(lons, reverse=True)
