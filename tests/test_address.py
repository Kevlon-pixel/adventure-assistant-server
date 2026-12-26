"""Адрес точки на карте. Сети здесь нет: Nominatim подменён."""

import asyncio
import json
import logging
import os
import sys
import time
from collections.abc import AsyncIterator, Callable

import httpx
import pytest

from app.core import cache as cache_module
from app.core.config import Settings, get_settings
from app.core.db import get_engine
from app.services import address

POINT = {"lat": 54.7139, "lon": 20.5015}
ATTRIBUTION = "© OpenStreetMap contributors"


def nominatim(distance_m: float = 0.0, **parts: str) -> dict:
    """Ответ Nominatim об объекте в `distance_m` метрах к северу от POINT."""
    lat = POINT["lat"] + distance_m / 111_195
    parts = {**parts, "city": "Калининград", "state": "Калининградская область", "postcode": "236006"}
    return {"address": parts, "geojson": {"type": "Point", "coordinates": [POINT["lon"], lat]}}


HOUSE = nominatim(road="улица Ленина", house_number="12")


class Source:
    """Подменённый источник: отвечает функцией `answer` и запоминает запросы."""

    def __init__(self) -> None:
        self.answer: Callable = lambda _: httpx.Response(200, json=HOUSE)
        self.requests: list[httpx.Request] = []
        self.times: list[float] = []

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        self.times.append(time.monotonic())
        answer = self.answer(request)
        return await answer if asyncio.iscoroutine(answer) else answer


@pytest.fixture
def settings(monkeypatch) -> Callable[..., None]:
    def change(**values) -> None:
        for name, value in values.items():
            monkeypatch.setattr(get_settings(), name, value)

    return change


@pytest.fixture
def source(settings, monkeypatch) -> Source:
    settings(geocoding_enabled=True, geocoding_url="http://nominatim.test", geocoding_interval_s=0)
    fake = Source()
    monkeypatch.setattr(
        address, "_new_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(fake))
    )
    return fake


@pytest.fixture
def ask(client):
    async def send(point: dict = POINT, **kwargs) -> httpx.Response:
        return await client.get("/destinations/address", params=point, **kwargs)

    return send


# --- Что считается адресом


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        (HOUSE, "улица Ленина, 12"),
        (nominatim(29, road="улица Ленина", house_number="12"), "улица Ленина, 12"),
        # Дом далеко: его номер — не адрес точки.
        (nominatim(31, road="улица Ленина", house_number="12"), "улица Ленина"),
        (nominatim(road="улица Ленина"), "улица Ленина"),
        (nominatim(101, road="улица Ленина", house_number="12", suburb="Хуфен"), "Хуфен"),
        (nominatim(square="площадь Победы", suburb="Хуфен"), "площадь Победы"),
        (nominatim(neighbourhood="Лермонтово", suburb="Хуфен"), "Лермонтово"),
        # Номер без улицы ничего не говорит.
        (nominatim(house_number="12"), None),
        (nominatim(301, road="улица Ленина", suburb="Хуфен"), None),
        # Город и регион приложение показывает само.
        (nominatim(), None),
        ({"error": "Unable to geocode"}, None),
    ],
)
async def test_address(ask, source, data, expected):
    source.answer = lambda _: httpx.Response(200, json=data)
    response = await ask()
    assert response.status_code == 200
    assert response.json() == {"address": expected, "attribution": ATTRIBUTION}


def test_distance_is_measured_to_the_outline():
    # Точка внутри большого здания, хотя до его центра далеко.
    lat, lon = POINT["lat"], POINT["lon"]
    ring = [[lon, lat], [lon + 0.01, lat], [lon + 0.01, lat + 0.01], [lon, lat + 0.01], [lon, lat]]
    outline = {"type": "Polygon", "coordinates": [ring]}
    assert address._distance_m(outline, lat + 0.0001, lon + 0.0001) == 0
    # Градус долготы на этой широте почти вдвое короче градуса широты.
    assert address._distance_m(outline, lat + 0.001, lon - 0.001) == pytest.approx(64.2, abs=0.5)


async def test_request_follows_the_terms_of_the_source(ask, source, settings, make_account):
    settings(source_contact="https://planner.example")
    account = await make_account()
    await ask({"lat": 54.713912, "lon": 20.501534}, headers=account.headers)
    request = source.requests[0]
    assert request.url.path == "/reverse"
    assert request.headers["User-Agent"] == "travel-planner-geocoding/0.1 (https://planner.example)"
    assert request.url.params["accept-language"] == "ru"
    # Точка округлена, о пользователе ничего нет.
    assert (request.url.params["lat"], request.url.params["lon"]) == ("54.7139", "20.5015")
    assert "Authorization" not in request.headers
    assert account.email not in str(request.url) + str(request.headers)


async def test_email_is_not_sent_to_the_source(ask, source, settings):
    settings(source_contact="owner@example.com")
    await ask()
    assert source.requests[0].headers["User-Agent"] == "travel-planner-geocoding/0.1"


# --- Отказы


@pytest.mark.parametrize(
    "point",
    [
        {},
        {"lat": 54.7},
        {"lat": 91, "lon": 20},
        {"lat": 54, "lon": 181},
        {"lat": "nan", "lon": 20},
        {"lat": "x", "lon": 1},
    ],
)
async def test_bad_coordinates(ask, source, point):
    assert (await ask(point)).status_code == 422
    assert source.requests == []


async def test_guest_limit(ask, source, settings, make_account):
    account = await make_account()
    settings(guest_rate_limit_per_min=1)
    assert (await ask()).status_code == 200
    refused = await ask()
    assert refused.status_code == 429
    assert "Retry-After" in refused.headers
    assert (await ask(headers=account.headers)).status_code == 200


def timed_out(request: httpx.Request) -> httpx.Response:
    raise httpx.ReadTimeout("timeout", request=request)


@pytest.mark.parametrize(
    ("answer", "retry_after"),
    [
        (timed_out, 15),
        (lambda _: httpx.Response(429, headers={"Retry-After": "120"}), 120),
        (lambda _: httpx.Response(429, headers={"Retry-After": "999999"}), 3600),
        (lambda _: httpx.Response(403), 3600),
        (lambda _: httpx.Response(503), 15),
        (lambda _: httpx.Response(302, headers={"Location": "http://elsewhere.test"}), 15),
        (lambda _: httpx.Response(200, text="<html>maintenance</html>"), 15),
        (lambda _: httpx.Response(200, json=[]), 15),
        (lambda _: httpx.Response(200, json={"address": {}}), 15),
        (lambda _: httpx.Response(200, json={**HOUSE, "geojson": {"type": "Point"}}), 15),
    ],
)
async def test_failure_pauses_requests(ask, source, answer, retry_after):
    source.answer = answer
    failed = await ask()
    assert failed.status_code == 503
    assert failed.headers["Retry-After"] == str(retry_after)

    # После сбоя источник какое-то время не беспокоят, и отказ приходит сразу.
    source.answer = lambda _: httpx.Response(200, json=HOUSE)
    paused = await ask()
    assert paused.status_code == 503
    assert retry_after - 1 <= int(paused.headers["Retry-After"]) <= retry_after
    assert len(source.requests) == 1

    await cache_module.close_cache()
    assert (await ask()).json()["address"] == "улица Ленина, 12"


async def test_slow_response_is_cut_off(ask, source, settings):
    async def slow(_: httpx.Request) -> httpx.Response:
        await asyncio.sleep(5)
        return httpx.Response(200, json=HOUSE)

    settings(geocoding_timeout_s=0.1)
    source.answer = slow
    started = time.monotonic()
    assert (await ask()).status_code == 503
    assert time.monotonic() - started < 2


def test_answer_comes_within_four_seconds():
    defaults = Settings(_env_file=None)
    fields = type(defaults).model_fields
    assert fields["geocoding_max_wait_s"].default + fields["geocoding_timeout_s"].default <= 4
    # Публичный сервер включает только владелец, согласившись с условиями.
    assert fields["geocoding_enabled"].default is False


async def test_disabled_source_is_not_asked(ask, source, settings):
    await ask()
    settings(geocoding_enabled=False)
    # Уже известные адреса отдаются и без источника.
    assert (await ask()).status_code == 200
    refused = await ask({"lat": 1, "lon": 1})
    assert refused.status_code == 503
    assert "Retry-After" in refused.headers
    assert len(source.requests) == 1


# --- Кэш и очередь


async def test_near_points_share_the_cache(ask, source):
    first = await ask({"lat": 54.71391, "lon": 20.50152})
    assert (await ask({"lat": 54.71388, "lon": 20.50149})).json() == first.json()
    assert len(source.requests) == 1
    await ask({"lat": 54.7141, "lon": 20.5015})
    assert len(source.requests) == 2


async def test_absent_address_is_cached_too(ask, source):
    source.answer = lambda _: httpx.Response(200, json={"error": "Unable to geocode"})
    for _ in range(2):
        assert (await ask()).json()["address"] is None
    assert len(source.requests) == 1


async def test_cache_expires(ask, source, settings):
    settings(geocoding_cache_ttl_s=100)
    await ask()
    left = [expires_at - time.monotonic() for expires_at, _ in cache_module.get_cache()._data.values()]
    assert len(left) == 1
    assert 90 < left[0] <= 100


async def test_simultaneous_requests_for_one_point_ask_once(ask, source, settings):
    settings(geocoding_interval_s=0.2)
    responses = await asyncio.gather(*(ask() for _ in range(4)))
    assert [response.status_code for response in responses] == [200] * 4
    assert len(source.requests) == 1


async def test_long_queue_is_refused_quickly(ask, source, settings):
    settings(geocoding_interval_s=60, geocoding_max_wait_s=0.2)
    assert (await ask()).status_code == 200
    started = time.monotonic()
    refused = await ask({"lat": 1, "lon": 1})
    assert refused.status_code == 503
    assert "Retry-After" in refused.headers
    assert time.monotonic() - started < 2
    assert len(source.requests) == 1


# Отдельный процесс сервера: спрашивает три точки подряд через общий Redis.
_WORKER = """
import asyncio, sys
from app.core.cache import close_cache
from app.services.address import find_address

async def main():
    for number in range(3):
        await find_address(float(sys.argv[1]) + number, 20.0)
    await close_cache()

asyncio.run(main())
"""


async def test_two_processes_share_the_pace():
    """Настоящий Redis: TEST_REDIS_URL=redis://localhost:PORT/0"""
    url = os.environ.get("TEST_REDIS_URL")
    if not url:
        pytest.skip("TEST_REDIS_URL is not set")
    cache = cache_module.RedisCache(url)
    keys = [key async for key in cache._redis.scan_iter("address:*")]
    if keys:
        await cache._redis.delete(*keys)
    await cache.close()

    times: list[float] = []
    active = overlapped = 0

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal active, overlapped
        await reader.readuntil(b"\r\n\r\n")
        times.append(time.monotonic())
        active += 1
        overlapped = max(overlapped, active)
        await asyncio.sleep(0.05)
        active -= 1
        body = json.dumps({"error": "Unable to geocode"}).encode()
        writer.write(b"HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Length: %d\r\n\r\n" % len(body) + body)
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    environment = {
        **os.environ,
        "APP_REDIS_URL": url,
        "APP_GEOCODING_ENABLED": "true",
        "APP_GEOCODING_URL": f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}",
        "APP_GEOCODING_INTERVAL_S": "0.5",
        "APP_GEOCODING_MAX_WAIT_S": "20",
    }
    try:
        workers = [
            await asyncio.create_subprocess_exec(sys.executable, "-c", _WORKER, start, env=environment)
            for start in ("10", "40")
        ]
        assert [await worker.wait() for worker in workers] == [0, 0]
    finally:
        server.close()
    assert len(times) == 6
    assert overlapped == 1
    assert min(b - a for a, b in zip(times, times[1:], strict=False)) >= 0.45


# --- Redis, база и журнал


async def test_hung_redis_refuses_in_time(ask, source, settings, monkeypatch):
    """Redis принимает соединение и молчит: общего темпа нет, поэтому источник не спрашивают."""
    peers: list[asyncio.StreamWriter] = []

    async def silent(_: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peers.append(writer)

    server = await asyncio.start_server(silent, "127.0.0.1", 0)
    cache = cache_module.RedisCache(f"redis://127.0.0.1:{server.sockets[0].getsockname()[1]}/0")
    monkeypatch.setattr(cache_module, "_cache", cache)
    settings(guest_rate_limit_per_min=1)
    try:
        started = time.monotonic()
        refused = await ask()
        assert refused.status_code == 503
        assert "Retry-After" in refused.headers
        assert time.monotonic() - started < 4
        assert source.requests == []
    finally:
        await cache.close()
        for writer in peers:
            writer.close()
        server.close()


@pytest.fixture
async def watched_cache(monkeypatch) -> AsyncIterator[list[tuple[str, int]]]:
    """Сколько соединений с базой занято при каждом обращении к кэшу."""
    held: list[tuple[str, int]] = []

    class WatchedCache(cache_module.MemoryCache):
        def __getattribute__(self, name: str):
            if name in {"get_json", "set_json", "acquire", "release"}:
                held.append((name, get_engine().pool.checkedout()))
            return super().__getattribute__(name)

    monkeypatch.setattr(cache_module, "_cache", WatchedCache())
    yield held


async def test_database_connection_is_not_held(ask, source, make_account, watched_cache):
    account = await make_account()

    def answer(_: httpx.Request) -> httpx.Response:
        watched_cache.append(("source", get_engine().pool.checkedout()))
        return httpx.Response(200, json=HOUSE)

    source.answer = answer
    watched_cache.clear()
    assert (await ask(headers=account.headers)).status_code == 200
    assert {name for name, _ in watched_cache} == {"get_json", "acquire", "source", "set_json", "release"}
    assert [entry for entry in watched_cache if entry[1]] == []


async def test_coordinates_are_not_logged(ask, source, caplog, monkeypatch):
    for name in ("httpx", "uvicorn.access", "planner.address"):
        # Настройка журнала в alembic выключает логгеры, созданные до миграций.
        monkeypatch.setattr(logging.getLogger(name), "disabled", False)
    with caplog.at_level(logging.INFO):
        await ask()
        source.answer = lambda _: httpx.Response(503)
        await ask({"lat": 1.2345, "lon": 2.3456})
        # Так пишет журнал запросов uvicorn.
        logging.getLogger("uvicorn.access").info(
            '%s - "%s %s HTTP/%s" %d',
            "10.0.0.1:5000",
            "GET",
            "/api/v1/destinations/address?lat=1.2345&lon=2.3456",
            "1.1",
            200,
        )
    assert "/reverse" in caplog.text
    assert "/destinations/address" in caplog.text
    assert "address lookup failed: HTTPStatusError 503" in caplog.text
    for value in ("54.7139", "20.5015", "1.2345", "2.3456"):
        assert value not in caplog.text
