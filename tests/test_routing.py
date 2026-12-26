import pytest

from app.schemas.routing import LineString, RouteLeg, RouteOut
from app.services import routing

POINTS = [
    {"lat": 54.7065, "lon": 20.5120},
    {"lat": 54.7220, "lon": 20.5226},
    {"lat": 54.7195, "lon": 20.4881},
]


async def test_fallback_route_is_approximate(client, make_account):
    account = await make_account()
    response = await client.post(
        "/routes", json={"profile": "foot", "points": POINTS}, headers=account.headers
    )
    assert response.status_code == 200
    route = response.json()
    assert route["approximate"] is True
    assert len(route["legs"]) == 2
    assert route["geometry"]["coordinates"][0] == [20.5120, 54.7065]
    # ~1,9 км + ~2,2 км по прямой с коэффициентом 1,3 — около 5,4 км и чуть больше часа пешком.
    assert 4800 < route["distance_m"] < 6000
    assert 3600 < route["duration_s"] < 4500
    assert route["distance_m"] == pytest.approx(sum(leg["distance_m"] for leg in route["legs"]), abs=0.2)


async def test_route_is_open_to_guests_and_needs_two_points(client, make_account):
    account = await make_account()
    # Без входа маршрут строится так же: гость ведёт поездки на устройстве.
    guest = await client.post("/routes", json={"points": POINTS})
    assert guest.status_code == 200
    assert len(guest.json()["legs"]) == 2
    one_point = await client.post("/routes", json={"points": POINTS[:1]}, headers=account.headers)
    assert one_point.status_code == 422


async def test_osrm_route_is_stored_and_reused(client, make_account, monkeypatch):
    account = await make_account()
    calls = 0

    async def fake_osrm(profile, points):
        nonlocal calls
        calls += 1
        route = RouteOut(
            profile=profile,
            distance_m=4321.0,
            duration_s=3000.0,
            geometry=LineString(coordinates=[[20.5120, 54.7065], [20.5200, 54.7150], [20.5226, 54.7220]]),
            legs=[RouteLeg(distance_m=4321.0, duration_s=3000.0)],
            approximate=False,
        )
        return route, ""

    monkeypatch.setattr(routing, "fetch_osrm_route", fake_osrm)
    body = {"profile": "foot", "points": POINTS[:2]}

    first = (await client.post("/routes", json=body, headers=account.headers)).json()
    assert first["approximate"] is False
    assert first["distance_m"] == 4321.0

    # Повтор берётся из кэша, маршрутизатор не вызывается.
    second = (await client.post("/routes", json=body, headers=account.headers)).json()
    assert second == first
    assert calls == 1

    # После сброса Redis маршрут поднимается из таблицы routes — снова без маршрутизатора.
    from app.core.cache import close_cache

    await close_cache()
    third = (await client.post("/routes", json=body, headers=account.headers)).json()
    assert calls == 1
    assert third["distance_m"] == 4321.0
    assert third["geometry"]["coordinates"] == first["geometry"]["coordinates"]

    # Другой профиль — другой маршрут.
    await client.post("/routes", json={**body, "profile": "car"}, headers=account.headers)
    assert calls == 2
