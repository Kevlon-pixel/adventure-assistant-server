"""Время в плане поездки по дорогам: то же, что приложение покажет на экране дня. OSRM подменён."""

import asyncio
from collections.abc import AsyncIterator, Callable
from itertools import pairwise

import httpx
import pytest

from app.core.config import get_settings
from app.core.db import get_engine
from app.core.types import Profile
from app.services import recommendations, routing
from app.services.geo import estimate_travel, haversine_m
from tests.test_trip_plan import KALININGRAD, city, names, near, request_plan

OWN, EXTERNAL = "own.test", "external.test"
MOSCOW = (55.7158, 37.5537)
WORLD = "POLYGON ((-180 -90, 180 -90, 180 90, -180 90, -180 -90))"

Point = tuple[float, float]


class Osrm:
    """Дорога вдвое длиннее прямой, скорость — 5 км/ч пешком и 40 км/ч на машине."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, list[Point]]] = []
        self.running = self.most_running = 0
        self.delay_s = 0.0
        self.snap_m = 5.0
        self.failure: Callable[[], httpx.Response] | None = None
        self.leg: Callable[[Point, Point, str], tuple[float, float]] = self.usual_leg

    @staticmethod
    def usual_leg(a: Point, b: Point, profile: str) -> tuple[float, float]:
        metres = round(2 * haversine_m(*a, *b), 1)
        return metres, round(metres / ((5 if profile == "foot" else 40) / 3.6), 1)

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        pairs = [pair.split(",") for pair in request.url.path.rsplit("/", 1)[1].split(";")]
        points = [(float(lat), float(lon)) for lon, lat in pairs]
        waypoints = [{"distance": self.snap_m}] * len(points)
        if "/nearest/" in request.url.path:
            return httpx.Response(200, json={"code": "Ok", "waypoints": waypoints})
        self.requests.append((request.url.host, points))
        self.running += 1
        self.most_running = max(self.most_running, self.running)
        try:
            await asyncio.sleep(self.delay_s)
        finally:
            self.running -= 1
        if self.failure:
            return self.failure()
        legs = [self.leg(a, b, request.url.path.split("/")[-2]) for a, b in pairwise(points)]
        route = {
            "distance": sum(metres for metres, _ in legs),
            "duration": sum(seconds for _, seconds in legs),
            "geometry": {"coordinates": [[lon, lat] for lat, lon in points]},
            "legs": [{"distance": metres, "duration": seconds} for metres, seconds in legs],
        }
        return httpx.Response(200, json={"code": "Ok", "waypoints": waypoints, "routes": [route]})


@pytest.fixture
async def osrm(monkeypatch) -> AsyncIterator[Osrm]:
    for name, value in {
        "osrm_foot_url": f"http://{OWN}",
        "osrm_car_url": f"http://{OWN}",
        "external_routing_enabled": True,
        "external_routing_foot_url": f"http://{EXTERNAL}",
        "external_routing_car_url": f"http://{EXTERNAL}",
        "external_routing_interval_s": 0,
    }.items():
        monkeypatch.setattr(get_settings(), name, value)
    fake = Osrm()
    async with httpx.AsyncClient(transport=httpx.MockTransport(fake)) as http:
        monkeypatch.setattr(routing, "_http", http)
        yield fake


def times(day: dict) -> list[str]:
    return [stop["start_time"][:5] for stop in day["stops"]]


async def test_next_place_starts_after_the_real_road(client, make_place, osrm):
    """Лужники до 10:45, дальше 23,5 минуты пешком: по прямой выходило 11:05, прийти раньше 11:09 нельзя."""
    osrm.leg = lambda a, b, profile: (1958.0, 1410.0)
    await make_place("Лужники", *KALININGRAD, popularity=0.9, visit_duration_min=45)
    await make_place("Монастырь", *near(KALININGRAD, 1200), popularity=0.5, visit_duration_min=45)

    [day] = (await request_plan(client, city(), profile="foot"))["days"]
    assert times(day) == ["10:00", "11:10"]
    second = day["stops"][1]
    assert (second["travel_distance_m"], second["travel_duration_s"]) == (1958, 1410)
    assert (day["distance_m"], day["duration_min"], day["approximate"]) == (1958, 115, False)
    assert day["return_leg"] is None


@pytest.mark.parametrize("profile", ["foot", "car"])
@pytest.mark.parametrize("start", [None, near(KALININGRAD, 1500, 900)])
async def test_plan_agrees_with_the_route_of_the_day(client, make_place, osrm, profile, start):
    for number in range(4):
        point = near(KALININGRAD, 500 * number, 300 * (number % 2))
        await make_place(f"Место {number}", *point, visit_duration_min=30)
    [day] = (await request_plan(client, city(start=start), profile=profile))["days"]
    assert len(day["stops"]) == 4 and len(osrm.requests) == 1

    ends = [{"lat": start[0], "lon": start[1]}] if start else []
    places = [{"lat": stop["place"]["lat"], "lon": stop["place"]["lon"]} for stop in day["stops"]]
    body = {"profile": profile, "points": [*ends, *places, *ends]}
    route = (await client.post("/routes", json=body)).json()
    # Экран получает тот же самый маршрут: он уже построен.
    assert len(osrm.requests) == 1

    shown = [(stop["travel_distance_m"], stop["travel_duration_s"]) for stop in day["stops"]]
    if start:
        shown.append((day["return_leg"]["distance_m"], day["return_leg"]["duration_s"]))
    else:
        assert shown.pop(0) == (0, 0)
    assert shown == [(leg["distance_m"], leg["duration_s"]) for leg in route["legs"]]
    assert day["distance_m"] == pytest.approx(route["distance_m"], abs=0.2)
    assert day["approximate"] is route["approximate"] is False


async def without_roads(client, monkeypatch, *cities: dict, **extra) -> dict:
    with monkeypatch.context() as patch:
        patch.setattr(get_settings(), "osrm_foot_url", "")
        patch.setattr(get_settings(), "external_routing_enabled", False)
        return await request_plan(client, *cities, **extra)


def refused() -> httpx.Response:
    raise httpx.ConnectError("no osrm")


@pytest.mark.parametrize("failure", [refused, lambda: httpx.Response(500), "slow", "no time"])
async def test_plan_is_made_without_osrm(client, make_place, osrm, monkeypatch, failure):
    for number in range(20):
        await make_place(f"Место {number}", *near(KALININGRAD, 200 * number))
    trip = city(days=3, start=KALININGRAD)
    expected = await without_roads(client, monkeypatch, trip, profile="foot")
    assert all(day["approximate"] and day["stops"] for day in expected["days"])

    monkeypatch.setattr(get_settings(), "external_routing_enabled", False)
    if failure == "slow":
        osrm.delay_s = 10
        monkeypatch.setattr(get_settings(), "osrm_timeout_s", 0.05)
    elif failure == "no time":
        osrm.delay_s = 10
        monkeypatch.setattr(recommendations, "TRIP_ROADS_DEADLINE_S", 0.5)
    else:
        osrm.failure = failure
    async with asyncio.timeout(5):
        assert await request_plan(client, trip, profile="foot") == expected
    assert osrm.requests


async def test_places_outside_the_map_are_never_side_by_side(client, make_place, osrm, monkeypatch):
    """Для точек вне своей карты OSRM отвечает «Ok» и 0 м: обе притянуты к одной дороге на границе."""
    osrm.leg = lambda a, b, profile: (0.0, 0.0)
    osrm.snap_m = 937_000.0
    await make_place("Лужники", *MOSCOW, visit_duration_min=45)
    await make_place("Монастырь", *near(MOSCOW, 1200), visit_duration_min=45)
    trip = city(MOSCOW)
    expected = await without_roads(client, monkeypatch, trip, profile="foot")
    assert expected["days"][0]["stops"][1]["travel_duration_s"] > 900

    # Карта не та: свой сервер о Москве не спрашивают.
    monkeypatch.setattr(get_settings(), "external_routing_enabled", False)
    assert await request_plan(client, trip, profile="foot") == expected and osrm.requests == []
    # Границу настроили неверно: ответ не принимается, потому что дорога слишком далеко от мест.
    monkeypatch.setattr(get_settings(), "osrm_region", WORLD)
    assert await request_plan(client, trip, profile="foot") == expected and len(osrm.requests) == 1


async def test_road_of_zero_length_is_estimated(client, make_place, osrm):
    """Соседние места OSRM притягивает к одной точке дороги, но мгновенно туда не попасть."""
    osrm.leg = lambda a, b, profile: (0.0, 0.0)
    points = [KALININGRAD, near(KALININGRAD, 120)]
    for number, point in enumerate(points):
        await make_place(f"Место {number}", *point, popularity=0.5 - number / 10, visit_duration_min=30)
    [day] = (await request_plan(client, city(), profile="foot"))["days"]
    metres, seconds = estimate_travel(*points[0], *points[1], Profile.foot)
    second = day["stops"][1]
    assert (second["travel_distance_m"], second["travel_duration_s"]) == pytest.approx(
        (metres, seconds), abs=0.1
    )
    assert times(day) == ["10:00", "10:35"]


async def overfull(make_place, minutes: int = 95) -> list[str]:
    """Четыре места в ряд через 400 м: с дорогой по прямой день полон почти до конца."""
    return [
        await make_place(
            f"Место {n}", *near(KALININGRAD, 400 * n), popularity=0.6 - n / 10, visit_duration_min=minutes
        )
        for n in range(4)
    ]


async def test_overfull_day_loses_the_last_optional_place(client, make_place, osrm, monkeypatch):
    ids = await overfull(make_place)
    before = await without_roads(client, monkeypatch, city(), profile="foot")
    assert names(before) in ([f"Место {n}" for n in order] for order in ((0, 1, 2, 3), (3, 2, 1, 0)))
    osrm.leg = lambda a, b, profile: (1500.0, 1080.0)

    def left(plan: dict) -> list[str]:
        [day] = plan["days"]
        assert day["duration_min"] <= 420 and not day["approximate"]
        return names(plan)

    async def plan_with(*chosen: str) -> dict:
        return await request_plan(client, city(), profile="foot", include_place_ids=list(chosen))

    # Самое известное место города остаётся, даже если стоит последним.
    row = [name for name in names(before) if name != "Место 0"]
    plan = await plan_with()
    assert left(plan) == [name for name in names(before) if name != row[-1]]
    assert plan["unplaced_place_ids"] == []
    # Без последнего места дорога пешком прежняя: второй раз её не спрашивают.
    assert len(osrm.requests) == (1 if names(before)[-1] == row[-1] else 2)

    # Выбранное пользователем остаётся, где бы в дне ни стояло: уступает другое.
    for number in (1, 2, 3):
        plan = await plan_with(ids[number])
        assert f"Место {number}" in left(plan) and len(names(plan)) == 3
        assert plan["unplaced_place_ids"] == []

    # Выбрано всё: что не поместилось, названо.
    plan = await plan_with(*ids)
    placed = {stop["place"]["id"] for stop in plan["days"][0]["stops"]}
    assert len(left(plan)) == 3 and set(plan["unplaced_place_ids"]) == set(ids) - placed


@pytest.mark.parametrize("profile", ["foot", "car"])
async def test_shortened_day_gets_a_new_way_back(client, make_place, osrm, profile):
    await overfull(make_place, minutes=90)
    osrm.leg = lambda a, b, _: (1000.0 + round(haversine_m(*a, *b)), 720.0)
    start = near(KALININGRAD, -200)
    plan = await request_plan(client, city(start=start), profile=profile)
    [day] = plan["days"]
    assert len(day["stops"]) == 3 and day["duration_min"] <= 420 and not day["approximate"]
    last = day["stops"][-1]["place"]
    back = 1000 + round(haversine_m(last["lat"], last["lon"], *start))
    assert day["return_leg"] == {"distance_m": back, "duration_s": 720}
    assert len(osrm.requests) == 2


async def test_dropped_interest_and_famous_place_are_reported(client, make_place, osrm):
    """Важное уходит последним, а если ушло — об этом сказано."""
    start = near(KALININGRAD, 0, 300)
    await make_place("Музей", *near(KALININGRAD, 100), popularity=0.9, visit_duration_min=200)
    await make_place(
        "Пляж", *near(KALININGRAD, 500), category="beach", popularity=0.1, visit_duration_min=180
    )
    osrm.leg = lambda a, b, profile: (1000.0, 720.0)
    plan = await request_plan(client, city(start=start), interests=["beach"], profile="foot")
    assert names(plan) == ["Пляж"] and plan["uncovered_interests"] == []
    assert [item["place"]["name"] for item in plan["highlights"]] == ["Музей"]

    osrm.leg = lambda a, b, profile: (12_000.0, 8640.0)
    far = near(KALININGRAD, 1, 300)
    plan = await request_plan(client, city(start=far), interests=["beach"], profile="foot")
    assert names(plan) == [] and plan["days"][0]["return_leg"] is None
    assert plan["uncovered_interests"] == [{"destination_index": 0, "interests": ["beach"]}]


@pytest.mark.parametrize(("center", "host", "most"), [(KALININGRAD, OWN, 4), (MOSCOW, EXTERNAL, 1)])
async def test_thirty_days_get_their_roads(client, make_place, osrm, monkeypatch, center, host, most):
    """Своему серверу — несколько запросов сразу, внешнему — по одному, как велят его условия."""
    for number in range(60):
        await make_place(f"Место {number:02}", *near(center, 40 * number), visit_duration_min=180)
    osrm.delay_s = 0.1
    # Дни одного плана не должны толкаться в очереди к внешнему серверу и терять в ней дорогу.
    monkeypatch.setattr(get_settings(), "external_routing_max_wait_s", 0.15)
    osrm.leg = lambda a, b, profile: (100.0, 77.0)
    plan = await request_plan(client, city(center, days=30), profile="foot")
    assert [len(day["stops"]) for day in plan["days"]] == [2] * 30
    assert all(not day["approximate"] and day["distance_m"] == 100 for day in plan["days"])
    assert [asked for asked, _ in osrm.requests] == [host] * 30
    assert osrm.most_running == most


async def test_days_without_time_for_the_road_keep_the_estimate(client, make_place, osrm, monkeypatch):
    for number in range(12):
        await make_place(f"Место {number}", *near(MOSCOW, 100 * number), visit_duration_min=180)
    osrm.delay_s = 0.4
    osrm.leg = lambda a, b, profile: (100.0, 77.0)
    monkeypatch.setattr(recommendations, "TRIP_ROADS_DEADLINE_S", 1.5)
    days = (await request_plan(client, city(MOSCOW, days=6), profile="foot"))["days"]
    exact = [not day["approximate"] for day in days]
    assert True in exact and False in exact and exact == sorted(exact, reverse=True)
    assert all(day["stops"][1]["travel_duration_s"] > 0 for day in days)


async def test_connections_are_free_while_the_road_is_built(client, make_account, make_place, osrm):
    account = await make_account()
    for number in range(2):
        await make_place(f"Место {number}", *near(KALININGRAD, 300 * number))
    held = []

    def leg(a: Point, b: Point, profile: str) -> tuple[float, float]:
        held.append(get_engine().pool.checkedout())
        return Osrm.usual_leg(a, b, profile)

    osrm.leg = leg
    response = await client.post(
        "/recommendations/trip-plan", json={"destinations": [city()]}, headers=account.headers
    )
    assert response.status_code == 200 and held == [0]
