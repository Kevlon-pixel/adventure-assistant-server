"""Выбор маршрутизатора, вежливость к внешнему серверу и срок годности маршрутов.
Сети здесь нет: оба сервера OSRM подменены."""

import asyncio
import os
import time
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy import event, func, select, update

from app.core import cache as cache_module
from app.core.config import Settings, get_settings
from app.core.db import get_engine, get_sessionmaker
from app.models import Route
from app.schemas.catalog import GeoPoint
from app.services import routing

KALININGRAD = [{"lat": 54.7065, "lon": 20.5120}, {"lat": 54.7220, "lon": 20.5226}]
TBILISI = [{"lat": 41.6934, "lon": 44.8015}, {"lat": 41.6880, "lon": 44.8090}]
OWN_HOST = "own.test"
EXTERNAL_HOST = "external.test"


def osrm_answer(
    request: httpx.Request, snap_m: float = 5.0, distance_m: float = 1500.0, version: str | None = None
) -> httpx.Response:
    # Граф, собранный без пометки, версии в ответе не даёт.
    marker = {"data_version": version} if version else {}
    coords = [[float(x) for x in c.split(",")] for c in request.url.path.rsplit("/", 1)[1].split(";")]
    leg = {"distance": distance_m, "duration": 1000.0, "steps": [], "summary": "", "weight": 1}
    route = {
        "geometry": {"type": "LineString", "coordinates": coords},
        "distance": distance_m,
        "duration": 1000.0,
        "legs": [leg] * (len(coords) - 1),
    }
    waypoints = [{"distance": snap_m, "location": c, "name": ""} for c in coords]
    answer = {"code": "Ok", "waypoints": waypoints, **marker}
    return httpx.Response(
        200, json=answer if "/nearest/" in request.url.path else {**answer, "routes": [route]}
    )


class Servers:
    """Подменённые серверы: отвечают функцией из `answers` и запоминают запросы."""

    def __init__(self) -> None:
        self.answers: dict[str, Callable] = {OWN_HOST: osrm_answer, EXTERNAL_HOST: osrm_answer}
        self.requests: list[httpx.Request] = []
        self.times: list[float] = []

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        self.times.append(time.monotonic())
        answer = self.answers[request.url.host](request)
        return await answer if asyncio.iscoroutine(answer) else answer

    @property
    def hosts(self) -> list[str]:
        """Кого просили построить маршрут."""
        return [request.url.host for request in self.requests if "/route/v1/" in request.url.path]


@pytest.fixture
def settings(monkeypatch) -> Callable[..., None]:
    def change(**values) -> None:
        for name, value in values.items():
            monkeypatch.setattr(get_settings(), name, value)

    return change


@pytest.fixture
async def servers(settings, monkeypatch) -> AsyncIterator[Servers]:
    settings(
        osrm_foot_url=f"http://{OWN_HOST}",
        osrm_car_url=f"http://{OWN_HOST}",
        external_routing_enabled=True,
        external_routing_foot_url=f"http://{EXTERNAL_HOST}/routed-foot",
        external_routing_car_url=f"http://{EXTERNAL_HOST}/routed-car",
        external_routing_interval_s=0,
    )
    fake = Servers()
    async with httpx.AsyncClient(transport=httpx.MockTransport(fake)) as http:
        monkeypatch.setattr(routing, "_http", http)
        yield fake


@pytest.fixture
def ask(client):
    async def send(points: list[dict], profile: str = "foot", headers: dict | None = None) -> dict:
        response = await client.post(
            "/routes", json={"profile": profile, "points": points}, headers=headers or {}
        )
        assert response.status_code == 200, response.text
        return response.json()

    return send


async def drop_redis() -> None:
    await cache_module.close_cache()


async def age_routes(**values) -> None:
    async with get_sessionmaker()() as session:
        await session.execute(update(Route).values(**values))
        await session.commit()


async def expire_routes() -> None:
    await age_routes(expires_at=datetime.now(UTC) - timedelta(seconds=1))
    await drop_redis()


# --- Выбор сервера


async def test_own_region_uses_own_osrm(ask, servers):
    route = await ask(KALININGRAD)
    assert servers.hosts == [OWN_HOST]
    assert route["approximate"] is False
    assert route["attribution"] == "© OpenStreetMap contributors"


@pytest.mark.parametrize("profile", ["foot", "car"])
async def test_other_cities_use_external_server(ask, servers, settings, profile):
    settings(source_contact="https://planner.example")
    route = await ask(TBILISI, profile)
    assert servers.hosts == [EXTERNAL_HOST]
    request = servers.requests[0]
    assert request.url.path == (
        f"/routed-{profile}/route/v1/{profile}/44.801500,41.693400;44.809000,41.688000"
    )
    assert request.headers["User-Agent"] == "travel-planner-routing/0.1 (https://planner.example)"
    assert route["approximate"] is False
    assert "OpenStreetMap" in route["attribution"]
    assert "FOSSGIS" in route["attribution"]


async def test_route_leaving_region_uses_external_server(ask, servers):
    # Калининград — Гданьск.
    await ask([KALININGRAD[0], {"lat": 54.3520, "lon": 18.6466}], "car")
    assert servers.hosts == [EXTERNAL_HOST]


@pytest.mark.parametrize(
    ("lat", "lon", "inside"),
    [
        (55.0815, 21.8886, True),  # Советск
        (55.0935, 21.9035, False),  # Панямуне, Литва, другой берег Немана
        (55.2220, 20.9130, True),  # Морское, Куршская коса
        (55.3037, 21.0056, False),  # Нида, Литва
        (54.6510, 19.9130, True),  # Балтийск
        (54.3867, 20.6394, True),  # Багратионовск
        (54.3797, 19.8196, False),  # Бранево, Польша
        (54.6386, 22.7560, False),  # Кибартай, Литва
    ],
)
def test_region_border(lat, lon, inside):
    assert routing.in_own_region([GeoPoint(lat=lat, lon=lon)]) is inside


async def test_region_is_configurable(ask, servers, settings):
    settings(osrm_region="POLYGON ((44 41, 45 41, 45 42, 44 42, 44 41))")
    await ask(TBILISI)
    await ask(KALININGRAD)
    assert servers.hosts == [OWN_HOST, EXTERNAL_HOST]


@pytest.mark.parametrize("wkt", ["POINT (20 54)", "not wkt"])
def test_bad_region_is_refused_at_start(wkt):
    with pytest.raises(ValidationError):
        Settings(osrm_region=wkt)


async def test_far_snap_of_own_osrm_is_not_a_route(ask, servers):
    servers.answers[OWN_HOST] = lambda request: osrm_answer(request, snap_m=2_162_746, distance_m=0)
    route = await ask(KALININGRAD)
    assert servers.hosts == [OWN_HOST, EXTERNAL_HOST]
    assert route["distance_m"] == 1500.0


async def test_far_snap_of_external_server_is_not_a_route(ask, servers):
    servers.answers[EXTERNAL_HOST] = lambda request: osrm_answer(request, snap_m=1001)
    route = await ask(TBILISI)
    assert route["approximate"] is True
    assert route["attribution"] is None


# --- Отказы и частота


def timed_out(request: httpx.Request) -> httpx.Response:
    raise httpx.ReadTimeout("timeout", request=request)


@pytest.mark.parametrize(
    "answer",
    [
        timed_out,
        lambda _: httpx.Response(429),
        lambda _: httpx.Response(503),
        lambda _: httpx.Response(302, headers={"Location": "http://elsewhere.test"}),
        lambda _: httpx.Response(200, text="<html>maintenance</html>"),
        lambda _: httpx.Response(200, json={"code": "Ok"}),
        lambda _: httpx.Response(200, json=[]),
    ],
)
async def test_failure_gives_approximate_route_and_pause(ask, servers, answer):
    servers.answers[EXTERNAL_HOST] = answer
    route = await ask(TBILISI)
    assert route["approximate"] is True
    assert route["attribution"] is None
    # Приближённый маршрут нигде не остаётся.
    async with get_sessionmaker()() as session:
        assert await session.scalar(select(func.count()).select_from(Route)) == 0

    # После сбоя сервер какое-то время не беспокоят, и ответ приходит сразу.
    servers.answers[EXTERNAL_HOST] = osrm_answer
    assert (await ask(TBILISI))["approximate"] is True
    assert len(servers.requests) == 1

    await drop_redis()
    assert (await ask(TBILISI))["approximate"] is False


async def test_no_path_is_not_a_failure_of_the_server(ask, servers):
    servers.answers[EXTERNAL_HOST] = lambda _: httpx.Response(400, json={"code": "NoRoute"})
    assert (await ask(TBILISI))["approximate"] is True
    servers.answers[EXTERNAL_HOST] = osrm_answer
    assert (await ask(TBILISI))["approximate"] is False


async def test_slow_response_is_cut_off(ask, servers, settings):
    async def slow(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(5)
        return osrm_answer(request)

    settings(external_routing_timeout_s=0.1)
    servers.answers[EXTERNAL_HOST] = lambda request: slow(request)
    started = time.monotonic()
    assert (await ask(TBILISI))["approximate"] is True
    assert time.monotonic() - started < 2


def test_retry_after_prolongs_the_pause():
    def error(value: str) -> httpx.HTTPStatusError:
        request = httpx.Request("GET", "http://external.test")
        response = httpx.Response(429, headers={"Retry-After": value})
        return httpx.HTTPStatusError("429", request=request, response=response)

    assert routing._pause_s(error("120")) == 120
    assert routing._pause_s(error("1")) == 30
    assert routing._pause_s(error("999999")) == 3600
    assert routing._pause_s(error("Wed, 21 Oct 2026 07:28:00 GMT")) == 30


def city(number: int) -> list[dict]:
    return [{"lat": 41.0 + number / 10, "lon": 44.8}, {"lat": 41.01 + number / 10, "lon": 44.8}]


async def test_requests_are_spaced_and_never_overlap(ask, servers, settings):
    active = 0
    overlapped = False

    async def answer(request: httpx.Request) -> httpx.Response:
        nonlocal active, overlapped
        overlapped = overlapped or active > 0
        active += 1
        await asyncio.sleep(0.3)
        active -= 1
        return osrm_answer(request)

    servers.answers[EXTERNAL_HOST] = lambda request: answer(request)
    settings(external_routing_interval_s=0.5, external_routing_max_wait_s=5)
    routes = await asyncio.gather(*(ask(city(n)) for n in range(3)))
    assert [route["approximate"] for route in routes] == [False] * 3
    assert not overlapped
    gaps = [b - a for a, b in zip(servers.times, servers.times[1:], strict=False)]
    assert len(gaps) == 2
    assert min(gaps) >= 0.49


async def test_long_queue_gives_approximate_route(ask, servers, settings):
    settings(external_routing_interval_s=60, external_routing_max_wait_s=0.2)
    started = time.monotonic()
    first, second = await ask(city(1)), await ask(city(2))
    assert first["approximate"] is False
    assert second["approximate"] is True
    assert len(servers.requests) == 1
    assert time.monotonic() - started < 2


async def test_external_server_is_not_asked_without_shared_lock(ask, servers, monkeypatch):
    class BrokenRedis(cache_module.MemoryCache):
        async def acquire(self, key: str, token: str, ttl_s: float) -> bool | None:
            return None

    monkeypatch.setattr(cache_module, "_cache", BrokenRedis())
    assert (await ask(TBILISI))["approximate"] is True
    assert servers.requests == []


async def test_external_server_can_be_disabled(ask, servers, settings):
    settings(external_routing_enabled=False)
    assert (await ask(TBILISI))["approximate"] is True
    assert (await ask(KALININGRAD))["approximate"] is False
    assert servers.hosts == [OWN_HOST]


async def test_database_connection_is_never_held_while_waiting(ask, servers, make_account, monkeypatch):
    """Вошедшего пользователя читают из базы до построения маршрута; ни Redis, ни маршрутизаторы
    не должны застать это соединение занятым."""
    account = await make_account()
    pool = get_engine().pool
    held: list[tuple[str, int]] = []
    user_reads = 0

    class WatchedCache(cache_module.MemoryCache):
        def __getattribute__(self, name: str):
            if name in {"get_json", "set_json", "acquire", "release"}:
                held.append((name, pool.checkedout()))
            return super().__getattribute__(name)

    def watched(request: httpx.Request) -> httpx.Response:
        held.append((request.url.path.split("/v1/")[0], pool.checkedout()))
        return osrm_answer(request)

    def count_user_reads(_conn, _cursor, statement, *_) -> None:
        nonlocal user_reads
        user_reads += "FROM users" in statement

    async def check(points: list[dict], *touched: str) -> None:
        nonlocal user_reads
        held.clear()
        user_reads = 0
        assert (await ask(points, headers=account.headers))["approximate"] is False
        assert [entry for entry in held if entry[1]] == []
        assert set(touched) <= {name for name, _ in held}
        # Освобождённое соединение не заставило читать пользователя ещё раз.
        assert user_reads == 1

    servers.answers = {OWN_HOST: watched, EXTERNAL_HOST: watched}
    monkeypatch.setattr(cache_module, "_cache", WatchedCache())
    event.listen(get_engine().sync_engine, "before_cursor_execute", count_user_reads)
    try:
        # Новый маршрут и его запись.
        await check(KALININGRAD, "get_json", "/route", "set_json")
        await check(TBILISI, "acquire", "/routed-foot/route", "release", "set_json")
        # Из Redis.
        await check(KALININGRAD, "get_json", "/nearest")
        await check(TBILISI, "get_json")
        # Из таблицы.
        monkeypatch.setattr(cache_module, "_cache", WatchedCache())
        await check(KALININGRAD, "/nearest", "set_json")
        await check(TBILISI, "set_json")
        # Просроченный: обновление.
        await age_routes(expires_at=datetime.now(UTC) - timedelta(seconds=1))
        monkeypatch.setattr(cache_module, "_cache", WatchedCache())
        await check(KALININGRAD, "/route", "set_json")
        await check(TBILISI, "/routed-foot/route", "set_json")
    finally:
        event.remove(get_engine().sync_engine, "before_cursor_execute", count_user_reads)


@pytest.mark.parametrize(
    ("profile", "far"),
    [
        ("foot", {"lat": 42.2679, "lon": 42.6946}),  # Тбилиси — Кутаиси
        ("car", {"lat": 54.7065, "lon": 20.5120}),  # Тбилиси — Калининград
    ],
)
async def test_too_far_route_is_not_requested(ask, servers, profile, far):
    route = await ask([TBILISI[0], far], profile)
    assert route["approximate"] is True
    assert servers.requests == []


async def test_distance_limit_counts_the_whole_route(ask, servers, settings):
    settings(route_max_foot_km=2)
    assert (await ask(TBILISI))["approximate"] is False
    assert (await ask(TBILISI * 3))["approximate"] is True


# --- Срок годности


async def test_expired_route_is_rebuilt(ask, servers):
    assert (await ask(TBILISI))["distance_m"] == 1500.0
    await drop_redis()
    await ask(TBILISI)
    assert len(servers.requests) == 1

    await expire_routes()
    servers.answers[EXTERNAL_HOST] = lambda request: osrm_answer(request, distance_m=1700.0)
    assert (await ask(TBILISI))["distance_m"] == 1700.0
    # Обновлённый маршрут снова хранится полный срок.
    await drop_redis()
    assert (await ask(TBILISI))["distance_m"] == 1700.0
    assert len(servers.requests) == 2


async def test_expired_route_is_kept_when_refresh_fails(ask, servers):
    first = await ask(TBILISI)
    await expire_routes()
    servers.answers[EXTERNAL_HOST] = lambda _: httpx.Response(503)
    assert await ask(TBILISI) == first

    # Прежний маршрут в Redis не попал: как только сервер ожил, маршрут обновляется.
    await drop_redis()
    servers.answers[EXTERNAL_HOST] = lambda request: osrm_answer(request, distance_m=1700.0)
    assert (await ask(TBILISI))["distance_m"] == 1700.0


async def test_redis_does_not_outlive_the_route(ask, servers):
    await ask(TBILISI)
    await age_routes(expires_at=datetime.now(UTC) + timedelta(seconds=100))
    await drop_redis()
    await ask(TBILISI)
    left = [t - time.monotonic() for t, _ in cache_module.get_cache()._data.values()]
    assert len(left) == 1
    assert left[0] <= 100


def own_map(version: str | None, distance_m: float) -> Callable:
    return lambda request: osrm_answer(request, distance_m=distance_m, version=version)


# None — граф, собранный прежним скриптом, без пометки версии.
@pytest.mark.parametrize("old_version", [None, "20261101T000000Z"])
async def test_routes_built_before_osrm_restart_are_outdated(ask, servers, old_version):
    servers.answers[OWN_HOST] = own_map(old_version, 1500.0)
    await ask(TBILISI)
    # Новый граф уже на диске, но OSRM ещё не перезапущен: ответ по прежней карте.
    assert (await ask(KALININGRAD))["distance_m"] == 1500.0
    await ask(KALININGRAD)
    assert servers.hosts == [EXTERNAL_HOST, OWN_HOST]

    # OSRM перезапущен: ни Redis, ни таблица прежний маршрут больше не отдают.
    servers.answers[OWN_HOST] = own_map("20261226T000000Z", 1700.0)
    assert (await ask(KALININGRAD))["distance_m"] == 1700.0
    await drop_redis()
    assert (await ask(KALININGRAD))["distance_m"] == 1700.0
    assert servers.hosts == [EXTERNAL_HOST, OWN_HOST, OWN_HOST]

    # Маршрутов внешнего сервера своя карта не касается.
    await ask(TBILISI)
    assert servers.hosts == [EXTERNAL_HOST, OWN_HOST, OWN_HOST]


async def test_table_does_not_serve_route_of_the_previous_map(ask, servers):
    servers.answers[OWN_HOST] = own_map("1", 1500.0)
    await ask(KALININGRAD)
    await drop_redis()
    servers.answers[OWN_HOST] = own_map("2", 1700.0)
    assert (await ask(KALININGRAD))["distance_m"] == 1700.0


async def test_saved_route_is_served_while_osrm_is_down(ask, servers, settings):
    settings(external_routing_enabled=False)
    first = await ask(KALININGRAD)
    servers.answers[OWN_HOST] = timed_out
    assert await ask(KALININGRAD) == first
    await drop_redis()
    assert await ask(KALININGRAD) == first


# --- Настоящий Redis: TEST_REDIS_URL=redis://localhost:PORT/0


@pytest.fixture
async def redis_caches() -> AsyncIterator[list[cache_module.RedisCache]]:
    """Два подключения — как два процесса сервера."""
    url = os.environ.get("TEST_REDIS_URL")
    if not url:
        pytest.skip("TEST_REDIS_URL is not set")
    caches = [cache_module.RedisCache(url) for _ in range(2)]
    await caches[0]._redis.delete("test:lock", "test:hit")
    yield caches
    for item in caches:
        await item.close()


async def test_redis_counter_always_expires(redis_caches):
    cache = redis_caches[0]
    # Ключ без срока — след сбоя между INCR и EXPIRE.
    await cache._redis.set("test:hit", 500)
    assert await cache.hit("test:hit", 60) == 501
    assert 0 < await cache._redis.ttl("test:hit") <= 60

    # Срок отсчитывается от первого обращения и не продлевается.
    await cache._redis.expire("test:hit", 10)
    assert await cache.hit("test:hit", 60) == 502
    assert await cache._redis.ttl("test:hit") <= 10


async def test_redis_lock_is_shared(redis_caches):
    first, second = redis_caches
    assert await first.acquire("test:lock", "a", 5) is True
    assert await second.acquire("test:lock", "b", 5) is False
    # Чужой замок не снимается.
    await second.release("test:lock", "b", 0)
    assert await second.acquire("test:lock", "b", 5) is False
    await first.release("test:lock", "a", 0.3)
    assert await second.acquire("test:lock", "b", 5) is False
    await asyncio.sleep(0.35)
    assert await second.acquire("test:lock", "b", 5) is True
    await second.release("test:lock", "b", -1)
    assert await first.acquire("test:lock", "a", 5) is True


async def test_broken_redis_denies_the_lock():
    cache = cache_module.RedisCache("redis://127.0.0.1:1/0")
    assert await cache.acquire("test:lock", "a", 5) is None
    await cache.release("test:lock", "a", 0)
    assert await cache.hit("test:hit", 60) == 0
    await cache.close()


async def test_hung_redis_is_treated_as_unavailable(ask, servers, settings, monkeypatch):
    """Redis принимает соединение и молчит."""
    peers: list[asyncio.StreamWriter] = []

    async def silent(_: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peers.append(writer)

    server = await asyncio.start_server(silent, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    cache = cache_module.RedisCache(f"redis://127.0.0.1:{port}/0")
    monkeypatch.setattr(cache_module, "_cache", cache)
    # Ограничение частоты не мешает, а отключается.
    settings(guest_rate_limit_per_min=1)
    try:
        for _ in range(2):
            started = time.monotonic()
            assert (await ask(KALININGRAD))["approximate"] is False
            assert (await ask(TBILISI))["approximate"] is True
            assert time.monotonic() - started < 5
        # Без общего замка внешний сервер не беспокоят.
        assert EXTERNAL_HOST not in servers.hosts
        assert await cache.ping() is False
    finally:
        await cache.close()
        for writer in peers:
            writer.close()
        server.close()
