"""Подбор поездки по городам: POST /recommendations/trip-plan."""

import asyncio
import json
import os
import random
import subprocess
import sys
import threading
import uuid
from dataclasses import replace
from datetime import UTC, datetime
from itertools import pairwise
from math import ceil
from pathlib import Path

import pytest
from sqlalchemy import delete, event, text, update

from app.core.config import get_settings
from app.core.db import get_engine, get_sessionmaker
from app.core.types import AreaStatus, Pace, Profile
from app.models import Area, Hotel, Place
from app.schemas.trip_plan import TripPlanDestination, TripPlanRequest
from app.services import recommendations
from app.services.geo import SPEED_KMH, estimate_travel, haversine_m
from app.services.recommender import (
    DAY_BUDGET_MIN,
    TRIP_MAX_KM,
    Candidate,
    CityStay,
    build_plan,
    build_trip,
    find_outstanding,
    interest_score,
)

URL = "/recommendations/trip-plan"
KALININGRAD = (54.7065, 20.5120)
SVETLOGORSK = (54.9439, 20.1514)


def city(center=KALININGRAD, days: int = 1, radius_km: float = 10, start=None, **extra) -> dict:
    return {
        "area_id": None,
        "name": "Город",
        "lat": center[0],
        "lon": center[1],
        "radius_km": radius_km,
        "days": days,
        "start": None if start is None else {"lat": start[0], "lon": start[1]},
        **extra,
    }


def near(center, north_m: float = 0, east_m: float = 0) -> tuple[float, float]:
    """Точка в стольких метрах от центра; для широты Калининграда точности хватает."""
    return center[0] + north_m / 111_200, center[1] + east_m / 64_300


async def request_plan(client, *cities: dict, interests=(), **extra) -> dict:
    body = {"destinations": list(cities), "interests": list(interests), "profile": "car", **extra}
    response = await client.post(URL, json=body)
    assert response.status_code == 200, response.text
    return response.json()


def names(plan: dict, destination: int | None = None) -> list[str]:
    return [
        stop["place"]["name"]
        for day in plan["days"]
        if destination is None or day["destination_index"] == destination
        for stop in day["stops"]
    ]


async def add_area(loaded: bool, status: AreaStatus) -> str:
    async with get_sessionmaker()() as session:
        area = Area(
            key=uuid.uuid4().hex,
            name="Калининград",
            location="SRID=4326;POINT(20.512 54.7065)",
            radius_km=15,
            status=status,
            loaded_at=datetime.now(UTC) if loaded else None,
            next_attempt_at=datetime.now(UTC),
        )
        session.add(area)
        await session.commit()
        return str(area.id)


async def test_days_go_through_the_cities_in_order(client, make_place):
    for number in range(12):
        await make_place(f"Калининград {number}", *near(KALININGRAD, 200 * number), popularity=0.9)
        await make_place(f"Светлогорск {number}", *near(SVETLOGORSK, 200 * number), popularity=0.9)

    plan = await request_plan(client, city(days=2), city(SVETLOGORSK), day_start="09:00")

    assert plan["profile"] == "car" and plan["uncovered_interests"] == []
    assert [(d["day_index"], d["destination_index"]) for d in plan["days"]] == [(0, 0), (1, 0), (2, 1)]
    assert all(day["stops"] and day["approximate"] for day in plan["days"])
    assert all(name.startswith("Калининград") for name in names(plan, 0))
    assert all(name.startswith("Светлогорск") for name in names(plan, 1))
    assert len(names(plan)) == len(set(names(plan)))
    assert all("09:00:00" <= day["stops"][0]["start_time"] <= "09:15:00" for day in plan["days"])


async def test_day_starts_and_ends_at_the_start_point(client, make_place):
    start = near(KALININGRAD, 3000, 2000)
    for number in range(5):
        await make_place(f"Место {number}", *near(KALININGRAD, -400 * number, 300 * number))

    day = (await request_plan(client, city(start=start), profile="foot"))["days"][0]

    points = [(stop["place"]["lat"], stop["place"]["lon"]) for stop in day["stops"]]
    there = estimate_travel(*start, *points[0], Profile.foot)
    back = estimate_travel(*points[-1], *start, Profile.foot)
    first = day["stops"][0]
    assert (first["travel_distance_m"], first["travel_duration_s"]) == pytest.approx(there, abs=0.1)
    assert (day["return_leg"]["distance_m"], day["return_leg"]["duration_s"]) == pytest.approx(back, abs=0.1)
    # Итоги дня включают обратный путь.
    travelled = sum(stop["travel_distance_m"] for stop in day["stops"]) + back[0]
    assert day["distance_m"] == pytest.approx(travelled, abs=1)
    last = day["stops"][-1]
    hours, minutes, _ = map(int, last["start_time"].split(":"))
    leaves = hours * 60 + minutes - 10 * 60 + last["duration_min"]
    assert day["duration_min"] == ceil(leaves + back[1] / 60)


async def test_without_a_start_the_day_goes_from_the_first_place_to_the_last(client, make_place):
    for number in range(5):
        await make_place(f"Место {number}", *near(KALININGRAD, 2000 + 400 * number), visit_duration_min=60)

    for profile in Profile:
        day = (await request_plan(client, city(), profile=profile))["days"][0]
        stops = day["stops"]
        assert len(stops) == 5 and day["return_leg"] is None
        assert (stops[0]["travel_distance_m"], stops[0]["travel_duration_s"]) == (0, 0)
        assert stops[0]["start_time"] == "10:00:00"
        points = [(stop["place"]["lat"], stop["place"]["lon"]) for stop in stops]
        between = sum(estimate_travel(*a, *b, profile)[0] for a, b in pairwise(points))
        assert day["distance_m"] == pytest.approx(between, abs=1)
        # Места на одной линии обходятся подряд: замыкать круг незачем.
        assert between == pytest.approx(1600 * 1.3, rel=0.01)
        hours, minutes, _ = map(int, stops[-1]["start_time"].split(":"))
        assert day["duration_min"] == (hours - 10) * 60 + minutes + stops[-1]["duration_min"]


async def test_days_of_one_place_without_a_start(client, make_place):
    chosen = await make_place("Выбранное", *near(KALININGRAD, 4000), popularity=0, visit_duration_min=250)
    await make_place("Музей", *near(KALININGRAD, -3000), visit_duration_min=250)
    # До него от города не дойти и не вернуться, даже если день с него и начать.
    remote = await make_place("Далёкое", *near(KALININGRAD, 9000), popularity=1)
    plan = await request_plan(client, city(days=3), profile="foot", include_place_ids=[chosen, remote])
    assert sorted(names(plan)) == ["Выбранное", "Музей"]
    assert plan["unplaced_place_ids"] == [remote]
    assert [(d["distance_m"], d["duration_min"], d["return_leg"]) for d in plan["days"]] == [
        (0, 250, None),
        (0, 250, None),
        (0, 0, None),
    ]


async def test_way_back_is_part_of_the_time_budget(client, make_place):
    # Дорога на машине — около 100 минут в один конец.
    far = near(KALININGRAD, 57_700)
    await make_place("Далеко", *far, visit_duration_min=90)
    trip = city(radius_km=90, start=KALININGRAD)
    plan = await request_plan(client, trip, pace="relaxed")
    assert names(plan) == ["Далеко"]
    # Без обратного пути хватило бы и на это.
    await make_place("Далеко и надолго", *far, visit_duration_min=150, popularity=1)
    plan = await request_plan(client, trip, pace="relaxed")
    assert names(plan) == ["Далеко"]


async def test_places_are_taken_within_the_radius_only(client, make_place):
    await make_place("Внутри", *near(KALININGRAD, 4900))
    await make_place("Снаружи", *near(KALININGRAD, 5100), popularity=1)
    # Старт у самого места за кругом города: круг всё равно считается от города.
    plan = await request_plan(client, city(radius_km=5, start=near(KALININGRAD, 5100)))
    assert names(plan) == ["Внутри"]


async def test_every_interest_is_represented(client, make_place):
    """Из Калининграда на машине beach + museum давали одни музеи: они известнее и ближе."""
    for number in range(60):
        await make_place(f"Музей {number}", *near(KALININGRAD, 50 * number), popularity=0.9)
    await make_place("Пляж", *near(KALININGRAD, 30_000), category="beach", popularity=0.05)

    old = await client.post(
        "/recommendations/plan",
        json={
            "start": {"lat": KALININGRAD[0], "lon": KALININGRAD[1]},
            "days": 1,
            "profile": "car",
            "interests": ["beach", "museum"],
        },
    )
    assert "Пляж" not in [stop["place"]["name"] for stop in old.json()["days"][0]["stops"]]

    plan = await request_plan(client, city(radius_km=90), interests=["beach", "museum", "art", "no_such"])
    assert "Пляж" in names(plan) and len(names(plan)) > 1
    assert plan["uncovered_interests"] == [{"destination_index": 0, "interests": ["art", "no_such"]}]


async def test_interest_that_does_not_fit_is_reported(client, make_place):
    await make_place("Музей", *KALININGRAD)
    await make_place("Пляж на весь день", *KALININGRAD, category="beach", visit_duration_min=700)
    # Пешком за день не обернуться.
    await make_place("Дальний парк", *near(KALININGRAD, 14_000), category="park")
    plan = await request_plan(
        client, city(radius_km=15), interests=["park", "museum", "beach"], profile="foot"
    )
    assert names(plan) == ["Музей"]
    assert plan["uncovered_interests"] == [{"destination_index": 0, "interests": ["park", "beach"]}]


async def test_remaining_time_goes_to_the_best_places(client, make_place):
    for number in range(30):
        await make_place(f"Безвестный {number}", *KALININGRAD, popularity=0.05)
    for number in range(3):
        await make_place(f"Известный {number}", *KALININGRAD, popularity=0.9, visit_duration_min=90)
    await make_place("Вне интересов", *KALININGRAD, category="park", popularity=1, visit_duration_min=90)
    plan = await request_plan(client, city(), interests=["museum"])
    assert {"Известный 0", "Известный 1", "Известный 2"} <= set(names(plan))
    # При равных затратах времени даже безвестный музей ценнее знаменитости вне интересов.
    assert "Вне интересов" not in names(plan)


async def test_places_do_not_repeat_when_a_city_is_visited_twice(client, make_place):
    for number in range(8):
        await make_place(f"Место {number}", *near(KALININGRAD, 100 * number))
    plan = await request_plan(client, city(), city(SVETLOGORSK), city())
    assert names(plan, 1) == []
    assert names(plan, 2)
    assert sorted(names(plan)) == [f"Место {number}" for number in range(8)]


async def test_neighbour_city_keeps_its_own_places(client, make_place):
    """Круг первого города накрывает второй, но к приезду туда должно остаться что посмотреть."""
    for number in range(4):
        await make_place(f"Калининград {number}", *near(KALININGRAD, 100 * number), popularity=0.2)
        await make_place(
            f"Светлогорск {number}",
            *near(SVETLOGORSK, 100 * number),
            popularity=1,
            visit_duration_min=90,
        )
    plan = await request_plan(client, city(radius_km=90, days=2), city(SVETLOGORSK))
    assert set(names(plan, 1)) == {f"Светлогорск {number}" for number in range(4)}


async def test_the_only_place_of_interest_goes_to_the_city_without_alternatives(client, make_place):
    await make_place("Общий пляж", *near(SVETLOGORSK, 500), category="beach", popularity=1)
    await make_place("Другой пляж", *near(KALININGRAD, 0, -40_000), category="beach", popularity=0.1)
    plan = await request_plan(client, city(radius_km=90), city(SVETLOGORSK), interests=["beach"])
    assert names(plan, 0) == ["Другой пляж"]
    assert names(plan, 1) == ["Общий пляж"]
    assert plan["uncovered_interests"] == []


async def test_few_places_give_short_and_empty_days(client, make_place):
    await make_place("Единственное", *near(KALININGRAD, 300))
    plan = await request_plan(client, city(days=2), interests=["museum"])
    assert names(plan) == ["Единственное"]
    assert plan["uncovered_interests"] == []
    assert plan["days"][1] == {
        "day_index": 1,
        "destination_index": 0,
        "stops": [],
        "distance_m": 0.0,
        "duration_min": 0,
        "return_leg": None,
        "approximate": True,
    }


async def test_hotels_and_hidden_places_are_not_suggested(client, make_place):
    await make_place("Скрытое", *KALININGRAD, popularity=1, is_published=False)
    # Отель в памятнике архитектуры бывает и в каталоге региона.
    await make_place("Отель", *KALININGRAD, category="architecture", source="osm", osm_type="way", osm_id=7)
    await make_place("Музей", *KALININGRAD, source="osm", osm_type="node", osm_id=7)
    async with get_sessionmaker()() as session:
        location = f"SRID=4326;POINT({KALININGRAD[1]} {KALININGRAD[0]})"
        session.add(Hotel(name="Отель", kind="hotel", location=location, osm_type="way", osm_id=7))
        await session.commit()
    assert names(await request_plan(client, city())) == ["Музей"]


async def test_unready_areas_are_all_listed(client, make_place):
    await make_place("Музей", *KALININGRAD)
    ready = await add_area(loaded=True, status=AreaStatus.ready)
    waiting = [
        await add_area(loaded=False, status=status)
        for status in (AreaStatus.pending, AreaStatus.loading, AreaStatus.failed)
    ]
    cities = [city(area_id=area) for area in (waiting[0], ready, None, *waiting[1:], waiting[0])]
    response = await client.post(URL, json={"destinations": cities, "interests": []})
    assert response.status_code == 409
    assert response.json() == {"detail": "area_not_ready", "area_ids": waiting}

    # Загруженная область готова и тогда, когда она обновляется.
    updating = await add_area(loaded=True, status=AreaStatus.loading)
    plan = await request_plan(client, city(area_id=updating), city(area_id=ready))
    assert names(plan) == ["Музей"]

    unknown = await client.post(URL, json={"destinations": [city(area_id=str(uuid.uuid4()))]})
    assert unknown.status_code == 404


@pytest.mark.parametrize(
    "body",
    [
        {"destinations": []},
        {"destinations": [city()] * 21},
        {"destinations": [city(days=16), city(days=15)]},
        {"destinations": [city(days=31)]},
        {"destinations": [city(days=0)]},
        {"destinations": [city(radius_km=0)]},
        {"destinations": [city(center=(91, 0))]},
        {"destinations": [city(start=(0, 181))]},
        {"destinations": [city(area_id="7")]},
        {"destinations": [city()], "profile": "bus"},
        {"destinations": [city()], "interests": ["\0"]},
    ],
)
async def test_validation(client, body):
    assert (await client.post(URL, json={"interests": [], **body})).status_code == 422


async def test_thirty_days_are_allowed(client):
    plan = await request_plan(client, *[city()] * 14, city(days=16))
    assert [day["destination_index"] for day in plan["days"]] == [*range(14), *[14] * 16]
    assert len((await request_plan(client, city(days=30)))["days"]) == 30


async def test_several_long_trips_wait_for_their_turn(client, make_place, monkeypatch):
    await make_place("Музей", *KALININGRAD)
    monkeypatch.setattr(recommendations, "TRIP_PLAN_WAIT_S", 30)
    body = {"destinations": [city(days=30)]}
    responses = await asyncio.gather(*(client.post(URL, json=body) for _ in range(6)))
    assert [response.status_code for response in responses] == [200] * 6


async def test_guests_share_the_limit_and_users_use_saved_interests(
    client, make_account, make_place, monkeypatch
):
    await make_place("Музей", *KALININGRAD)
    account = await make_account(interests=["museum", "beach"])
    monkeypatch.setattr(get_settings(), "guest_rate_limit_per_min", 2)
    body = {"destinations": [city()]}
    plan = {"start": {"lat": KALININGRAD[0], "lon": KALININGRAD[1]}, "days": 1}
    assert (await client.post(URL, json=body)).status_code == 200
    assert (await client.post("/recommendations/plan", json=plan)).status_code == 200
    assert (await client.post(URL, json=body)).status_code == 429

    response = await client.post(URL, json=body, headers=account.headers)
    assert response.json()["uncovered_interests"] == [{"destination_index": 0, "interests": ["beach"]}]
    bad = await client.post(URL, json=body, headers={"Authorization": "Bearer garbage"})
    assert bad.status_code == 429


async def test_far_famous_places_do_not_hide_near_ones(client, make_place, monkeypatch):
    """Отель на краю большого круга: пешком до знаменитостей в центре не дойти."""
    monkeypatch.setattr(recommendations, "MAX_CANDIDATES", 2)
    monkeypatch.setattr(recommendations, "MAX_PER_INTEREST", 2)
    for number in range(5):
        await make_place(f"Знаменитый {number}", *KALININGRAD, popularity=1)
    hotel = near(KALININGRAD, 25_000)
    await make_place("Рядом с отелем", *near(hotel, 300), popularity=0.1)
    plan = await request_plan(client, city(radius_km=30, start=hotel), interests=["museum"], profile="foot")
    assert names(plan) == ["Рядом с отелем"]


async def test_little_known_places_of_interest_reach_the_plan(client, make_place, monkeypatch):
    """Известные места не должны вытеснять из кандидатов то, что пользователь выбрал сам."""
    monkeypatch.setattr(recommendations, "MAX_CANDIDATES", 3)
    for number in range(4):
        await make_place(f"Музей {number}", *near(KALININGRAD, 100 * number), popularity=0.9)
    pier = near(KALININGRAD, 400, 1200)
    await make_place("Городской пляж", *pier, category="beach", popularity=0.05)
    await make_place("Скрытый пляж", *pier, category="beach", popularity=0.1, is_published=False)

    chosen = names(await request_plan(client, city(), interests=["beach"], profile="foot"))
    # Известные места остаются в кандидатах, а без интересов малоизвестное не добавляется.
    assert "Городской пляж" in chosen and "Скрытый пляж" not in chosen and "Музей 0" in chosen
    assert "Городской пляж" not in names(await request_plan(client, city(), profile="foot"))


async def test_candidates_are_chosen_among_nearby_places_only(make_place, monkeypatch):
    """Каталог других городов не должен замедлять подбор: таблица мест читается один раз, по индексу
    расстояния, а не сверяется целиком со списком подходящих."""
    monkeypatch.setattr(recommendations, "MAX_CANDIDATES", 2)
    monkeypatch.setattr(recommendations, "MAX_PER_INTEREST", 2)
    for number, (category, popularity) in enumerate(
        [("museum", 0.9), ("museum", 0.8), ("museum", 0.7), ("beach", 0.3), ("beach", 0.2), ("beach", 0.1)]
    ):
        await make_place(f"{category} {number}", *KALININGRAD, category=category, popularity=popularity)
    await make_place("Скрытый музей", *KALININGRAD, popularity=1, is_published=False)

    statements: list[tuple[str, tuple]] = []

    def remember(_connection, _cursor, statement, parameters, *_):
        statements.append((statement, parameters))

    engine = get_engine().sync_engine
    event.listen(engine, "before_cursor_execute", remember)
    try:
        async with get_sessionmaker()() as session:
            destination = TripPlanDestination(**city())
            request = TripPlanRequest(destinations=[destination])
            stay = await recommendations._city_stay(session, destination, {"museum", "beach"}, request)
            statement, parameters = statements[-1]
            # Без последовательного чтения видно, есть ли у запроса путь через индексы.
            await session.execute(text("SET LOCAL enable_seqscan = off"))
            connection = (await (await session.connection()).get_raw_connection()).driver_connection
            plan = "\n".join(row[0] for row in await connection.fetch("EXPLAIN " + statement, *parameters))
    finally:
        event.remove(engine, "before_cursor_execute", remember)
    assert [(c.category, c.popularity) for c in stay.candidates] == [
        ("museum", 0.9),
        ("museum", 0.8),
        ("beach", 0.3),
        ("beach", 0.2),
    ]
    assert "ix_places_location" in plan
    assert "Seq Scan on places" not in plan


@pytest.mark.parametrize("deleted", [True, False])
async def test_places_gone_during_the_calculation_are_left_out(client, make_place, monkeypatch, deleted):
    points = {name: near(KALININGRAD, 0, 700 * n) for n, name in enumerate(("А", "Б", "Пляж", "В"), start=1)}
    ids = {
        name: await make_place(name, *point, category="beach" if name == "Пляж" else "museum")
        for name, point in points.items()
    }
    loop = asyncio.get_running_loop()
    gone: list[str] = []

    async def remove() -> None:
        async with get_sessionmaker()() as session:
            chosen = Place.id.in_([ids[name] for name in gone])
            await session.execute(
                delete(Place).where(chosen)
                if deleted
                else update(Place).where(chosen).values(is_published=False)
            )
            await session.commit()

    def interrupted(*args):
        trip = build_trip(*args)
        asyncio.run_coroutine_threadsafe(remove(), loop).result(10)
        return trip

    trip = city(start=KALININGRAD)
    before = await request_plan(client, trip, interests=["beach"], profile="foot", pace="intense")
    assert set(names(before)) == set(ids) and before["uncovered_interests"] == []
    monkeypatch.setattr(recommendations, "build_trip", interrupted)
    gone += ["Пляж", "В"]
    without_start = await request_plan(client, city(), interests=["beach"], profile="foot", pace="intense")
    assert set(names(without_start)) == {"А", "Б"}
    [day] = without_start["days"]
    assert day["stops"][0]["travel_distance_m"] == 0 and day["return_leg"] is None
    between = estimate_travel(*points["А"], *points["Б"], Profile.foot)[0]
    assert day["distance_m"] == pytest.approx(between, abs=1)

    plan = await request_plan(client, trip, interests=["beach"], profile="foot", pace="intense")
    assert set(names(plan)) == {"А", "Б"}
    assert plan["uncovered_interests"] == [{"destination_index": 0, "interests": ["beach"]}]
    # Дорога и время посчитаны без пропавших мест.
    day = plan["days"][0]
    there_and_back = 2 * estimate_travel(*KALININGRAD, *points["Б"], Profile.foot)[0]
    assert day["distance_m"] == pytest.approx(there_and_back, abs=1)
    legs = [stop["travel_distance_m"] for stop in day["stops"]] + [day["return_leg"]["distance_m"]]
    assert sum(legs) == pytest.approx(day["distance_m"], abs=1)
    assert day["duration_min"] < before["days"][0]["duration_min"]

    gone += ["А", "Б"]
    [empty] = (await request_plan(client, city(), profile="foot"))["days"]
    assert (empty["stops"], empty["distance_m"], empty["return_leg"]) == ([], 0, None)


async def test_calculation_does_not_block_the_server(client, make_place, monkeypatch):
    await make_place("Музей", *KALININGRAD)
    started, release = threading.Event(), threading.Event()

    def slow(*args):
        started.set()
        assert release.wait(10)
        return build_trip(*args)

    monkeypatch.setattr(recommendations, "build_trip", slow)
    planning = asyncio.create_task(request_plan(client, city()))
    try:
        await asyncio.to_thread(started.wait, 10)
        assert (await client.get("/categories")).status_code == 200
        assert not planning.done()
    finally:
        release.set()
    assert names(await planning) == ["Музей"]


async def test_heavy_plans_leave_connections_and_get_a_quick_refusal(
    client, make_account, make_place, monkeypatch
):
    """Подборы не держат соединений с базой, пока считают или ждут, а лишние сразу получают отказ."""
    await make_place("Музей", *KALININGRAD)
    account = await make_account()
    monkeypatch.setattr(recommendations, "TRIP_PLAN_WAIT_S", 30)
    started, release = threading.Event(), threading.Event()
    running = []

    def slow(*args):
        running.append(1)
        started.set()
        assert release.wait(20)
        return build_trip(*args)

    monkeypatch.setattr(recommendations, "build_trip", slow)
    waiting = recommendations.MAX_WAITING_TRIP_DAYS // 30
    accepted = recommendations.MAX_TRIP_PLANS + waiting
    body = {"destinations": [city(days=30)], "interests": []}
    # Вошедший занимает соединение ещё при проверке токена.
    plans = [
        asyncio.create_task(client.post(URL, json=body, headers=account.headers)) for _ in range(accepted)
    ]
    try:
        await asyncio.to_thread(started.wait, 10)
        while recommendations._waiting_trip_days < waiting * 30:
            await asyncio.sleep(0.01)
        assert len(running) == recommendations.MAX_TRIP_PLANS
        assert get_engine().pool.checkedout() == 0

        refused = await asyncio.gather(*(client.post(URL, json=body) for _ in range(30)))
        assert {response.status_code for response in refused} == {503}
        assert {response.headers["retry-after"] for response in refused} == {"5"}
        assert (await client.get("/users/me", headers=account.headers)).status_code == 200
    finally:
        release.set()
    responses = await asyncio.gather(*plans)
    assert [names(response.json()) for response in responses] == [["Музей"]] * accepted


async def test_ordinary_trips_wait_for_their_turn(client, make_place):
    """Короткие поездки подбираются за доли секунды: отказывать им из-за очереди незачем."""
    await make_place("Музей", *KALININGRAD)
    body = {"destinations": [city(days=3)]}
    responses = await asyncio.gather(*(client.post(URL, json=body) for _ in range(15)))
    assert {response.status_code for response in responses} == {200}


async def test_failed_calculation_frees_its_turn(client, make_place, monkeypatch):
    await make_place("Музей", *KALININGRAD)

    def broken(*args):
        raise RuntimeError("сбой расчёта")

    with monkeypatch.context() as patch:
        patch.setattr(recommendations, "build_trip", broken)
        for _ in range(recommendations.MAX_TRIP_PLANS):
            with pytest.raises(RuntimeError):
                await client.post(URL, json={"destinations": [city()]})
    monkeypatch.setattr(recommendations, "TRIP_PLAN_WAIT_S", 0.05)
    assert names(await request_plan(client, city())) == ["Музей"]


async def test_waiting_for_a_turn_is_limited(client, make_place, monkeypatch):
    await make_place("Музей", *KALININGRAD)
    monkeypatch.setattr(recommendations, "TRIP_PLAN_WAIT_S", 0.05)
    slots = [recommendations._trip_plan_slot(1) for _ in range(recommendations.MAX_TRIP_PLANS)]
    for slot in slots:
        await slot.__aenter__()
    try:
        response = await client.post(URL, json={"destinations": [city()]})
        assert response.status_code == 503 and response.headers["retry-after"] == "5"
    finally:
        for slot in slots:
            await slot.__aexit__(None, None, None)
    assert names(await request_plan(client, city())) == ["Музей"]


async def test_equally_known_places_are_ordered_by_name(client, make_place):
    for name in ("В", "А", "Д", "Б", "Г"):
        await make_place(name, *KALININGRAD, visit_duration_min=400)
    assert names(await request_plan(client, city(days=5))) == ["А", "Б", "В", "Г", "Д"]


async def test_chosen_places_are_planned_first(client, make_place, monkeypatch):
    """Места, выбранные пользователем, стоят в плане, хотя по интересам и известности не прошли бы."""
    monkeypatch.setattr(recommendations, "MAX_CANDIDATES", 5)
    for number in range(12):
        await make_place(f"Музей {number}", *near(KALININGRAD, 50 * number), popularity=0.7)
    tower = await make_place("Башня", *near(KALININGRAD, 0, 4000), category="monument", popularity=0.1)
    hall = await make_place("Ратуша", *near(KALININGRAD, 2000), category="architecture", popularity=0)
    far = await make_place("За городом", *near(KALININGRAD, 30_000), popularity=0.9)
    remote = await make_place("Не дойти", *near(KALININGRAD, 9000), popularity=0.9)
    hidden = await make_place("Скрытое", *KALININGRAD, popularity=0.9, is_published=False)

    async def plan_with(*ids: str) -> dict:
        return await request_plan(
            client, city(), interests=["museum"], profile="foot", include_place_ids=list(ids)
        )

    plain = await plan_with()
    assert not {"Башня", "Ратуша"} & set(names(plain)) and plain["unplaced_place_ids"] == []
    unknown = str(uuid.uuid4())
    plan = await plan_with(unknown, tower, far, hall, remote, hidden, tower)
    assert {"Башня", "Ратуша", "Музей 0"} <= set(names(plan))
    assert plan["unplaced_place_ids"] == [unknown, far, remote, hidden]
    assert len(names(plan)) == len(set(names(plan))) and plan["uncovered_interests"] == []
    assert plan["days"][0]["distance_m"] <= TRIP_MAX_KM[Profile.foot] * 1000 + 1


async def test_outstanding_places_are_offered_beside_the_plan(client, make_place):
    """Места не по интересам в план не попадают, но самые известные приходят отдельно."""
    await make_place("Музей", *KALININGRAD, popularity=0.8)
    ids = {
        name: await make_place(name, *near(KALININGRAD, 500 * n), category="monument", popularity=popularity)
        for n, (name, popularity) in enumerate(
            [("Башня", 0.94), ("Арка", 0.93), ("Колонна", 0.92), ("Врата", 0.91), ("Памятник", 0.78)], start=1
        )
    }
    await make_place("Скрытая башня", *near(KALININGRAD, 1000), popularity=0.95, is_published=False)
    stay = city(days=1)
    # Весь день занимает то, что выбрал пользователь.
    long = await make_place("Весь день", *KALININGRAD, popularity=0, visit_duration_min=415)

    async def highlights(*cities: dict, include: str) -> tuple[list, dict]:
        plan = await request_plan(client, *cities, profile="foot", include_place_ids=[include])
        assert all(set(item) == {"destination_index", "place"} for item in plan["highlights"])
        return [(h["destination_index"], h["place"]["name"]) for h in plan["highlights"]], plan

    offered, plan = await highlights(stay, include=long)
    assert offered == [(0, "Башня"), (0, "Арка"), (0, "Колонна")]
    assert "Весь день" in names(plan) and plan["highlights"][0]["place"]["id"] == ids["Башня"]
    # То, что пользователь добавил, предлагать уже незачем.
    offered, plan = await highlights(stay, include=ids["Башня"])
    assert "Башня" in names(plan) and not {name for _, name in offered} & set(names(plan))


async def test_highlight_gone_during_the_calculation_gives_way_to_the_next(client, make_place, monkeypatch):
    long = await make_place("Весь день", *KALININGRAD, popularity=0, visit_duration_min=400)
    for n in range(4):
        await make_place(f"Башня {n}", *near(KALININGRAD, 500 * (n + 1)), popularity=0.94 - n / 100)
    chosen = await make_place("Выбранное", *near(KALININGRAD, 50), popularity=0, visit_duration_min=5)
    loop = asyncio.get_running_loop()

    async def hide() -> None:
        async with get_sessionmaker()() as session:
            gone = Place.name.in_(["Башня 0", "Выбранное"])
            await session.execute(update(Place).where(gone).values(is_published=False))
            await session.commit()

    def interrupted(*args):
        trip = build_trip(*args)
        asyncio.run_coroutine_threadsafe(hide(), loop).result(10)
        return trip

    monkeypatch.setattr(recommendations, "build_trip", interrupted)
    plan = await request_plan(client, city(), profile="foot", include_place_ids=[long, chosen])
    assert [item["place"]["name"] for item in plan["highlights"]] == ["Башня 1", "Башня 2", "Башня 3"]
    assert names(plan) == ["Весь день"] and plan["unplaced_place_ids"] == [chosen]


async def test_at_most_twenty_places_can_be_chosen(client):
    for count, status in ((20, 200), (21, 422)):
        ids = [str(uuid.uuid4()) for _ in range(count)]
        response = await client.post(URL, json={"destinations": [city()], "include_place_ids": ids})
        assert response.status_code == status


async def test_waiting_time_is_enough_for_ordinary_trips_only():
    """Ждать дольше незачем: приложение само повторит запрос."""
    assert 3 <= recommendations.TRIP_PLAN_WAIT_S <= 10


async def test_one_of_namesakes_side_by_side_is_suggested(client, make_place):
    """Музей Лувр и замок Лувр — разные записи каталога, но смотреть их дважды незачем."""
    museum = await make_place("Лувр", *KALININGRAD, popularity=0.94, visit_duration_min=60)
    castle = await make_place("«Лувр»", *near(KALININGRAD, 63), category="castle", popularity=0.88)
    await make_place("Лувр", *near(KALININGRAD, 1000), category="art", popularity=0.5)

    async def plan_with(*ids: str) -> list[tuple[str, str]]:
        plan = await request_plan(client, city(days=2), include_place_ids=list(ids))
        offered = [h["place"] for h in plan["highlights"]]
        places = [stop["place"] for day in plan["days"] for stop in day["stops"]] + offered
        return sorted((place["name"], place["category"]) for place in places)

    assert await plan_with() == [("Лувр", "art"), ("Лувр", "museum")]
    # Выбранное пользователем остаётся, даже если соседнее известнее.
    assert await plan_with(castle) == [("«Лувр»", "castle"), ("Лувр", "art")]
    assert await plan_with(castle, museum) == [("«Лувр»", "castle"), ("Лувр", "art"), ("Лувр", "museum")]


async def test_namesake_is_not_offered_beside_the_plan(client, make_place):
    await make_place("Лувр", *KALININGRAD, popularity=0.94, visit_duration_min=400)
    await make_place("Лувр", *near(KALININGRAD, 100), popularity=0.9, visit_duration_min=400)
    plan = await request_plan(client, city())
    assert names(plan) == ["Лувр"] and plan["highlights"] == []


async def test_unreadable_names_give_way_to_readable(client, make_place):
    """Название из одних иероглифов пользователю ничего не скажет."""
    for number in range(4):
        point = near(KALININGRAD, 100 * number)
        await make_place(f"漢字博物館{number}", *point, popularity=0.55, visit_duration_min=180)
        await make_place(f"Музей {number}", *point, visit_duration_min=180)
    chosen = await make_place("泉屋博古館", *near(KALININGRAD, 300), popularity=0, visit_duration_min=180)

    plan = await request_plan(client, city(days=2), interests=["museum"])
    assert sorted(names(plan)) == [f"Музей {number}" for number in range(4)]
    # Выбранное пользователем остаётся, а при нехватке читаемых день не пустует.
    assert "泉屋博古館" in names(await request_plan(client, city(days=2), include_place_ids=[chosen]))
    assert len(names(await request_plan(client, city(days=3)))) == 6


# Ниже — сам алгоритм, без базы.


def test_unreadable_outstanding_place_is_offered_when_there_is_no_other():
    unreadable = replace(sight("寺", 0.94), readable=False)
    readable = sight("башня", 0.93, 1000)
    assert outstanding(unreadable, readable) == [readable]
    assert outstanding(unreadable, readable, planned=(readable,)) == [unreadable]


@pytest.mark.parametrize("start", [None, KALININGRAD])
@pytest.mark.parametrize("known", [0.1, 0.9])
def test_unreadable_place_is_added_to_a_half_empty_day_only(start, known):
    """Остаток почти полного дня иероглифами не добивается, а полупустой день ими дополняется."""

    def place(minutes: int, popularity: float = 0.5, readable: bool = True) -> Candidate:
        return Candidate(uuid.uuid4(), *KALININGRAD, "museum", popularity, minutes, readable)

    unreadable = [place(30, known, readable=False) for _ in range(20)]

    def planned(*readable: Candidate) -> list[Candidate]:
        stay = CityStay(KALININGRAD, start, 1, [*readable, *unreadable])
        [[day]] = build_trip([stay], set(), Profile.foot, Pace.normal)
        return [stop.candidate for stop in day.stops]

    full = [place(150), place(100)]
    assert set(planned(*full)) == set(full)
    # Занятой становится половина дня, а не весь: 150 минут и ещё две по 30.
    assert sorted(c.visit_min for c in planned(full[0])) == [30, 30, 150]


def test_days_without_a_start_stay_near_the_center():
    """Когда дорога до первого места ничего не стоит, день мог бы начаться и на краю области."""
    rnd = random.Random(4)
    radius_m = 5700
    places = []
    while len(places) < 400:
        north, east = rnd.uniform(-1, 1), rnd.uniform(-1, 1)
        if north**2 + east**2 <= 1:
            point = near(KALININGRAD, north * radius_m, east * radius_m)
            category, minutes = rnd.choice("abcdefg"), rnd.choice([20, 30, 45, 60, 90])
            places.append(Candidate(uuid.UUID(int=len(places)), *point, category, 0.7, minutes))
    [trip] = build_trip([CityStay(KALININGRAD, None, 10, places)], set(), Profile.foot, Pace.normal)
    remoteness = [
        sum(haversine_m(*KALININGRAD, s.candidate.lat, s.candidate.lon) for s in day.stops) / len(day.stops)
        for day in trip
    ]
    # В среднем по кругу до места две трети радиуса.
    assert sum(remoteness) / len(remoteness) < 0.62 * radius_m


@pytest.mark.parametrize("profile", list(Profile))
def test_days_without_a_start_fit_the_limits(profile):
    for seed in range(15):
        places = scatter(200, seed, 0.05 if profile is Profile.foot else 0.5)
        stays = [CityStay(KALININGRAD, None, 3, places), CityStay(SVETLOGORSK, None, 2, places)]
        interests = {"museum", "beach"}
        for plan in build_trip(stays, interests, profile, Pace.normal, [places[0].id]):
            assert interests <= {stop.candidate.category for day in plan for stop in day.stops}
            for day in plan:
                points = [(s.candidate.lat, s.candidate.lon) for s in day.stops]
                metres = sum(estimate_travel(*a, *b, profile)[0] for a, b in pairwise(points))
                assert day.stops[0].arrive_min == day.stops[0].travel_distance_m == 0
                assert day.return_distance_m == day.return_duration_s == 0
                assert day.distance_m == pytest.approx(metres, abs=1)
                assert metres <= TRIP_MAX_KM[profile] * 1000 + 1
                assert day.duration_min <= DAY_BUDGET_MIN[Pace.normal]


def sight(name: str, popularity: float, north_m: float = 0, category: str = "monument") -> Candidate:
    return Candidate(
        uuid.uuid5(uuid.NAMESPACE_OID, name), *near(KALININGRAD, north_m), category, popularity, 30
    )


def outstanding(*places: Candidate, planned: tuple[Candidate, ...] = ()) -> list[Candidate]:
    stay = CityStay(KALININGRAD, KALININGRAD, 1, list(places))
    return find_outstanding([stay], {c.id for c in planned})[0]


def test_only_really_known_places_are_outstanding():
    cathedral, gate, tower = sight("собор", 0.809), sight("ворота", 0.78, 500), sight("башня", 0.94, 1000)
    # Первое место маленького города ещё не выдающееся.
    assert outstanding(gate, sight("маяк", 0.6, 900)) == []
    assert outstanding(gate, cathedral) == [cathedral]
    # А рядом с мировой знаменитостью выдающимся не будет и собор.
    assert outstanding(cathedral, tower) == [tower]
    # Знаменитость остаётся мерой, даже когда сама уже в плане.
    assert outstanding(cathedral, tower, planned=(tower,)) == []


def test_parts_of_a_known_place_are_not_outstanding():
    louvre = sight("Лувр", 0.94, category="museum")
    statue, pyramid = sight("статуя", 0.92, 170), sight("пирамида", 0.93, 15, "architecture")
    church, column = sight("церковь", 0.91, -170, "religion"), sight("колонна", 0.9, 400)
    places = [column, statue, louvre, church, pyramid]
    assert outstanding(*places) == [louvre, church, column]
    # Музей в плане — его части тем более не отдельные места.
    assert outstanding(*places, planned=(louvre,)) == [church, column]


def test_outstanding_place_belongs_to_the_nearest_city():
    tower, cathedral = sight("башня", 0.94, 6000), sight("собор", 0.93, 1000)
    places = [tower, cathedral]
    stays = [
        CityStay(KALININGRAD, KALININGRAD, 1, places),
        CityStay(near(KALININGRAD, 7000), KALININGRAD, 1, places),
        # Второй заезд в тот же город.
        CityStay(KALININGRAD, KALININGRAD, 1, places),
    ]
    assert find_outstanding(stays, set()) == [[cathedral], [tower], []]


def test_chosen_places_stay_whatever_else_is_near():
    """Выбранное не вытесняют ни известные места, ни интересы, ни соседний город."""
    rnd = random.Random(2)
    for seed in range(25):
        places = scatter(150, seed, 0.03)
        chosen = rnd.sample(places, 6)
        stays = [
            CityStay(KALININGRAD, KALININGRAD, 2, places),
            CityStay(near(KALININGRAD, 1500), KALININGRAD, 2, places),
        ]
        interests = set(rnd.sample(["museum", "park", "beach", "monument", "art"], seed % 5))
        trip = build_trip(stays, interests, Profile.foot, Pace.normal, [c.id for c in chosen])
        days = [day for plan in trip for day in plan]
        planned = [stop.candidate for day in days for stop in day.stops]
        assert set(chosen) <= set(planned) and len(planned) == len(set(planned)) > len(chosen)
        assert all(d.duration_min <= 420 and d.distance_m <= 15_001 for d in days)
        for plan in trip:
            assert interests <= {stop.candidate.category for day in plan for stop in day.stops}


def test_chosen_place_covers_its_interest():
    """Замок уже выбран: другому незачем занимать время, которого хватает только на пляж."""

    def place(category: str, popularity: float, visit_min: int) -> Candidate:
        return Candidate(uuid.uuid4(), *KALININGRAD, category, popularity, visit_min)

    chosen, castle, beach = place("castle", 0.1, 60), place("castle", 0.9, 180), place("beach", 0.1, 150)
    stay = CityStay(KALININGRAD, KALININGRAD, 1, [chosen, castle, beach])
    [[day]] = build_trip([stay], {"castle", "beach"}, Profile.foot, Pace.relaxed, [chosen.id])
    assert {stop.candidate for stop in day.stops} == {chosen, beach}


def test_chosen_place_is_not_given_to_an_earlier_city():
    chosen, other = sight("замок", 0.9, 200, "castle"), sight("руины", 0.1, -4000, "castle")
    stays = [
        CityStay(near(KALININGRAD, -500), KALININGRAD, 1, [chosen, other]),
        CityStay(KALININGRAD, KALININGRAD, 1, [chosen, other]),
    ]
    trip = build_trip(stays, {"castle"}, Profile.foot, Pace.normal, [chosen.id])
    assert [[stop.candidate for stop in plan[0].stops] for plan in trip] == [[other], [chosen]]


def test_as_many_chosen_places_as_possible_are_planned():
    long = Candidate(uuid.UUID(int=1), *KALININGRAD, "museum", 1, 300)
    short = [Candidate(uuid.UUID(int=n), *KALININGRAD, "park", 0, 100) for n in range(2, 5)]
    stay = CityStay(KALININGRAD, KALININGRAD, 1, [long, *short])
    ids = [long.id, *(c.id for c in short)]
    [[day]] = build_trip([stay], set(), Profile.foot, Pace.relaxed, ids)
    assert {stop.candidate for stop in day.stops} == set(short)


def scatter(count: int, seed: int = 1, spread: float = 0.1) -> list[Candidate]:
    rnd = random.Random(seed)
    categories = ["museum", "park", "beach", "monument", "art"]
    return [
        Candidate(
            id=uuid.UUID(int=rnd.getrandbits(128)),
            lat=KALININGRAD[0] + rnd.uniform(-spread, spread),
            lon=KALININGRAD[1] + rnd.uniform(-spread, spread),
            category=rnd.choice(categories),
            popularity=rnd.random(),
            visit_min=rnd.choice([15, 20, 30, 60, 90, 120]),
        )
        for _ in range(count)
    ]


@pytest.mark.parametrize("profile", list(Profile))
@pytest.mark.parametrize("pace", list(Pace))
def test_every_day_fits_the_budget(profile, pace):
    places = scatter(300)
    stays = [CityStay(KALININGRAD, KALININGRAD, 3, places), CityStay(SVETLOGORSK, KALININGRAD, 2, places)]
    trip = build_trip(stays, {"museum", "beach", "art"}, profile, pace)
    days = [day for plan in trip for day in plan]
    assert [len(plan) for plan in trip] == [3, 2]
    assert all(day.stops and day.duration_min <= DAY_BUDGET_MIN[pace] for day in days)
    ids = [stop.candidate.id for day in days for stop in day.stops]
    assert len(ids) == len(set(ids))


def test_plan_is_deterministic():
    stays = [CityStay(KALININGRAD, KALININGRAD, 5, scatter(500))]
    interests = ["museum", "beach", "art", "park"]
    first = build_trip(stays, set(interests), Profile.car, Pace.normal)
    assert first == build_trip(stays, set(reversed(interests)), Profile.car, Pace.normal)


def test_faster_places_are_used_when_the_best_do_not_fit_together():
    def place(category: str, popularity: float, visit_min: int) -> Candidate:
        return Candidate(uuid.uuid4(), *KALININGRAD, category, popularity, visit_min)

    best = [place(category, 1.0, 130) for category in ("museum", "park", "beach")]
    quick = [place(category, 0.0, 90) for category in ("museum", "park", "beach")]
    stay = CityStay(KALININGRAD, KALININGRAD, 1, best + quick)
    trip = build_trip([stay], {"museum", "park", "beach"}, Profile.car, Pace.relaxed)
    assert {stop.candidate.category for stop in trip[0][0].stops} == {"museum", "park", "beach"}


def test_scarce_interests_are_shared_between_overlapping_cities():
    """Каждому городу хватает пляжа, только если они поделены между городами правильно."""
    beaches = [Candidate(uuid.uuid4(), *near(KALININGRAD, 100 * n), "beach", 0.5, 60) for n in range(3)]
    stays = [
        CityStay(KALININGRAD, KALININGRAD, 1, options) for options in (beaches, beaches[:2], beaches[:1])
    ]
    trip = build_trip(stays, {"beach"}, Profile.foot, Pace.normal)
    assert [len(plan[0].stops) for plan in trip] == [1, 1, 1]


def test_scarce_place_is_released_through_a_chain_of_cities():
    """Третьему городу нужен пляж первого, а первому для этого — пляж второго: вдвоём не поменяться."""
    first, second, third = (
        Candidate(uuid.uuid4(), *near(KALININGRAD, 100 * n), "beach", 0.9 - n / 10, 60) for n in range(3)
    )
    stays = [
        CityStay(KALININGRAD, KALININGRAD, 1, options)
        for options in ([first, second], [second, third], [first])
    ]
    trip = build_trip(stays, {"beach"}, Profile.foot, Pace.normal)
    assert [[stop.candidate for stop in plan[0].stops] for plan in trip] == [[second], [third], [first]]


@pytest.mark.parametrize("profile", list(Profile))
def test_travel_of_a_day_is_limited(profile):
    """Ни интерес, ни известность не заставят пройти или проехать за день больше предела."""
    cities = longest = 0
    for seed in range(60):
        rnd = random.Random(seed)
        spread = rnd.choice([0.03, 0.08]) * (1 if profile is Profile.foot else 10)
        places = scatter(rnd.choice([5, 40, 200]), seed, spread)
        start = near(KALININGRAD, rnd.uniform(-3000, 3000), rnd.uniform(-3000, 3000))
        stays = [CityStay(KALININGRAD, start, rnd.randint(1, 4), places) for _ in range(rnd.choice([1, 2]))]
        interests = set(rnd.sample(["museum", "park", "beach", "monument", "art"], rnd.randint(0, 4)))
        for stay, plan in zip(
            stays, build_trip(stays, interests, profile, rnd.choice(list(Pace))), strict=True
        ):
            cities += 1
            for day in plan:
                points = [stay.start, *((s.candidate.lat, s.candidate.lon) for s in day.stops), stay.start]
                metres = sum(estimate_travel(*a, *b, profile)[0] for a, b in pairwise(points))
                assert day.distance_m == pytest.approx(metres, abs=1)
                assert metres <= TRIP_MAX_KM[profile] * 1000 + 1
                longest = max(longest, metres)
    # Задачи такие, что предел и правда мешает.
    assert cities > 60 and longest > TRIP_MAX_KM[profile] * 900


def test_interest_that_is_too_far_to_walk_is_left_out():
    castle = Candidate(uuid.uuid4(), *near(KALININGRAD, 7000), "castle", 1, 30)
    museum = Candidate(uuid.uuid4(), *near(KALININGRAD, 500), "museum", 0.2, 30)
    stay = CityStay(KALININGRAD, KALININGRAD, 2, [castle, museum])
    chosen = {
        profile: {
            stop.candidate
            for day in build_trip([stay], {"castle"}, profile, Pace.normal)[0]
            for stop in day.stops
        }
        for profile in Profile
    }
    assert chosen == {Profile.foot: {museum}, Profile.car: {castle, museum}}


def test_a_trifle_of_the_chosen_category_does_not_take_a_day():
    """При узком интересе в начало списка попадает и каземат на окраине: главным он не становится."""
    rnd = random.Random(3)
    sights = [
        Candidate(
            uuid.UUID(int=n),
            *near(KALININGRAD, rnd.uniform(-1500, 1500), rnd.uniform(-1500, 1500)),
            rnd.choice(["museum", "park", "religion", "architecture"]),
            rnd.uniform(0.6, 0.9),
            30,
        )
        for n in range(80)
    ]
    fort = Candidate(uuid.UUID(int=100), *near(KALININGRAD, 300), "history", 0.5, 40)
    casemate = Candidate(uuid.UUID(int=101), *near(KALININGRAD, 0, -5500), "history", 0.15, 40)
    stay = CityStay(KALININGRAD, KALININGRAD, 3, [*sights, fort, casemate])
    [trip] = build_trip([stay], {"history"}, Profile.foot, Pace.normal)
    chosen = [stop.candidate for day in trip for stop in day.stops]
    assert fort in chosen and casemate not in chosen


async def test_single_start_plan_is_unchanged(client, make_place):
    """Прежний подбор нужен старым версиям приложения: ни новых полей, ни других мест."""
    await make_place("Музей", *near(KALININGRAD, 300))
    body = {"start": {"lat": KALININGRAD[0], "lon": KALININGRAD[1]}, "days": 1}
    plan = (await client.post("/recommendations/plan", json=body)).json()
    assert set(plan) == {"profile", "days"}
    assert set(plan["days"][0]) == {"day_index", "stops", "distance_m", "duration_min"}
    assert set(plan["days"][0]["stops"][0]) == {
        "place",
        "start_time",
        "duration_min",
        "travel_distance_m",
        "travel_duration_s",
    }

    places = scatter(40)
    days = build_plan(places, {"museum", "beach"}, 2, KALININGRAD, Profile.car, Pace.normal)
    # Образец получен до появления подбора по городам.
    assert [[places.index(stop.candidate) for stop in day.stops] for day in days] == [
        [2, 15, 16, 27, 22, 38, 5, 20],
        [36, 19, 39, 8, 6, 26],
    ]
    assert [(day.distance_m, day.duration_min) for day in days] == [(47784.2, 426), (37747.3, 417)]


_HASH_SEED_SCRIPT = """
import uuid
from app.core.types import Pace, Profile
from app.services.recommender import Candidate, CityStay, build_trip
interests = {"museum", "park", "beach", "art", "nature", "castle", "history"}
# Все интересы одинаково дороги, а помещаются только четыре: выбор решает порядок перебора.
places = [Candidate(uuid.UUID(int=n), 54.7, 20.5, name, 0.5, 100) for n, name in enumerate(sorted(interests))]
trip = build_trip([CityStay((54.7, 20.5), (54.7, 20.5), 1, places)], interests, Profile.car, Pace.normal)
print([stop.candidate.category for stop in trip[0][0].stops])
"""


def test_plan_does_not_depend_on_the_hash_seed():
    """Порядок множества строк свой у каждого запуска сервера, а план должен быть одинаковым."""
    plans = {
        subprocess.run(
            [sys.executable, "-c", _HASH_SEED_SCRIPT],
            env={**os.environ, "PYTHONHASHSEED": str(seed)},
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        for seed in range(5)
    }
    assert len(plans) == 1


def test_categories_alternate_within_a_day():
    museums = [Candidate(uuid.uuid4(), *KALININGRAD, "museum", 0.6, 60) for _ in range(10)]
    parks = [Candidate(uuid.uuid4(), *KALININGRAD, "park", 0.5, 60) for _ in range(10)]
    stay = CityStay(KALININGRAD, KALININGRAD, 1, museums + parks)
    day = build_trip([stay], set(), Profile.foot, Pace.normal)[0][0]
    categories = [stop.candidate.category for stop in day.stops]
    assert sorted(categories) == ["museum"] * 4 + ["park"] * 3


@pytest.mark.parametrize(("days", "famous"), [(1, 60), (10, 200)])
def test_near_places_are_considered_behind_scattered_famous_ones(days, famous):
    """Знаменитости разбросаны по кругу в 6 км; пешеходу нужны и чуть менее известные места рядом."""
    rnd = random.Random(5)
    ring = [
        Candidate(
            uuid.UUID(int=n),
            *near(KALININGRAD, rnd.choice([-1, 1]) * 5000, rnd.uniform(-5000, 5000)),
            f"far{n % 7}",
            0.8,
            30,
        )
        for n in range(famous)
    ]
    close = [
        Candidate(uuid.UUID(int=1000 + n), *near(KALININGRAD, 100 * n), f"near{n % 7}", 0.7, 30)
        for n in range(20)
    ]
    trip = build_trip(
        [CityStay(KALININGRAD, KALININGRAD, days, ring + close)], set(), Profile.foot, Pace.normal
    )
    planned = {stop.candidate.id for day in trip[0] for stop in day.stops}
    assert len(planned & {c.id for c in close}) >= min(8 * days, len(close))


def catalog_places() -> list[Candidate]:
    minutes = {"museum": 90, "castle": 60, "park": 60, "nature": 90, "beach": 120, "entertainment": 120}
    minutes |= {"history": 40, "sight": 30, "religion": 30, "monument": 15}
    records = json.loads(Path("data/places_kaliningrad.json").read_text(encoding="utf-8"))
    records.sort(key=lambda record: (-record["popularity"], record["name"]))
    return [
        Candidate(
            uuid.UUID(int=number),
            record["lat"],
            record["lon"],
            record["category"],
            record["popularity"],
            minutes.get(record["category"], 20),
        )
        for number, record in enumerate(records)
        if haversine_m(*KALININGRAD, record["lat"], record["lon"]) <= 15_000
    ]


def test_known_places_are_not_pushed_out_by_trifles_nearby():
    """Зоопарк с соседями — на другом конце города от собора: по одному они проигрывали мелочи рядом."""
    places = catalog_places()
    trip = build_trip([CityStay(KALININGRAD, KALININGRAD, 7, places)], set(), Profile.foot, Pace.normal)[0]
    chosen = [stop.candidate for day in trip for stop in day.stops]
    # Два десятка самых известных мест города помещаются в неделю почти целиком.
    assert len(set(places[:20]) & set(chosen)) >= 19
    assert sum(day.distance_m for day in trip) / 7 <= 10_000

    # Прежний подбор тратит на день больше отведённого, поэтому сравнивается с небольшим запасом.
    old = build_plan(places, set(), 7, KALININGRAD, Profile.foot, Pace.normal)
    before = [stop.candidate for day in old for stop in day.stops]
    assert sum(c.popularity >= 0.6 for c in chosen) >= 0.95 * sum(c.popularity >= 0.6 for c in before)
    total, total_before = (sum(interest_score(c, set()) for c in plan) for plan in (chosen, before))
    assert total >= 0.95 * total_before


@pytest.mark.parametrize("days", [2, 5])
def test_slow_pace_means_less_walking(days):
    stay = CityStay(KALININGRAD, KALININGRAD, days, catalog_places())
    [trip] = build_trip([stay], set(), Profile.foot, Pace.relaxed)
    # Три десятых дня на дорогу и немного сверху — ради места, которое того стоит.
    comfort_m = DAY_BUDGET_MIN[Pace.relaxed] * 0.3 * SPEED_KMH[Profile.foot] * 1000 / 60
    assert sum(day.distance_m for day in trip) / days <= 1.1 * comfort_m


def test_long_days_do_not_mean_long_walks():
    """При быстром темпе день длиннее, но пешком и тогда — около десяти километров."""
    stay = CityStay(KALININGRAD, KALININGRAD, 3, catalog_places())
    [trip] = build_trip([stay], set(), Profile.foot, Pace.intense)
    assert 8_000 <= sum(day.distance_m for day in trip) / 3 <= 10_500


def test_single_start_plan_considers_fifteen_places_a_day():
    """Прежний подбор смотрит только на лучшие места, поэтому мелочь у порога их не вытесняет."""
    famous = [
        Candidate(uuid.uuid4(), *near(KALININGRAD, 2000, 100 * n), "museum", 0.9, 30) for n in range(14)
    ]
    fifteenth = Candidate(uuid.uuid4(), *KALININGRAD, "park", 0.5, 30)
    sixteenth = Candidate(uuid.uuid4(), *KALININGRAD, "art", 0.4, 30)
    places = [*famous, fifteenth, sixteenth]
    [day] = build_plan(places, set(), 1, KALININGRAD, Profile.foot, Pace.normal)
    chosen = [stop.candidate for stop in day.stops]
    assert fifteenth in chosen and sixteenth not in chosen


def test_place_is_not_held_back_when_the_neighbour_has_another():
    """Первому городу хватает любого пляжа, а второму нужен короткий, чтобы успеть и в музей."""
    museum = Candidate(uuid.uuid4(), *KALININGRAD, "museum", 0.5, 200)
    short = Candidate(uuid.uuid4(), *KALININGRAD, "beach", 0.9, 90)
    long = Candidate(uuid.uuid4(), *KALININGRAD, "beach", 0.1, 200)
    stays = [
        CityStay(KALININGRAD, KALININGRAD, 1, [short, long]),
        CityStay(KALININGRAD, KALININGRAD, 1, [museum, short, long]),
    ]
    trip = build_trip(stays, {"museum", "beach"}, Profile.foot, Pace.relaxed)
    assert [{stop.candidate for stop in plan[0].stops} for plan in trip] == [{long}, {museum, short}]


def test_a_remote_group_of_known_places_can_replace_a_weak_day():
    """Зоопарк далеко от собора и стоит дня только вместе с соседями: при заполнении по одному
    месту он не попадал в план и на пять дней."""
    places = catalog_places()
    zoo = next(c for c in places if c.category == "entertainment")
    trip = build_trip([CityStay(KALININGRAD, KALININGRAD, 5, places)], set(), Profile.foot, Pace.normal)[0]
    assert zoo in [stop.candidate for day in trip for stop in day.stops]


@pytest.mark.parametrize("days", [2, 3])
@pytest.mark.parametrize("scale", [1.0, 0.5])
def test_the_main_sight_of_a_world_city_is_in_a_short_trip(days, scale):
    """Как Эйфелева башня в Париже: до центра час пешком, а в центре сотни почти столь же известных
    мест. Решает место в списке города, а не сама известность, поэтому шкала не важна."""
    rnd = random.Random(1)
    categories = ["museum", "park", "monument", "art", "religion", "architecture"]
    centre = [
        Candidate(
            uuid.UUID(int=n),
            *near(KALININGRAD, rnd.uniform(-1500, 1500), rnd.uniform(-1500, 1500)),
            rnd.choice(categories),
            scale * rnd.uniform(0.8, 0.93),
            rnd.choice([15, 20, 30, 60]),
        )
        for n in range(300)
    ]
    tower = Candidate(uuid.uuid4(), *near(KALININGRAD, 0, -3700), "architecture", scale * 0.94, 15)
    stay = CityStay(KALININGRAD, KALININGRAD, days, [*centre, tower])
    trip = build_trip([stay], set(), Profile.foot, Pace.normal)[0]
    assert tower in [stop.candidate for day in trip for stop in day.stops]
