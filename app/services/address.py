"""Адрес точки на карте.

Источник — Nominatim. Условия публичного сервера (https://operations.osmfoundation.org/policies/nominatim/):
не больше запроса в секунду на всё приложение, понятный User-Agent, кэш, подпись и возможность
отключить или сменить сервер без обновления приложения. Обход карты по сетке запрещён.
"""

import asyncio
import json
import logging
import math
import time
import uuid
from typing import Any

import httpx
import shapely

from app.core.cache import get_cache
from app.core.config import get_settings
from app.core.errors import OverloadedError
from app.schemas.address import AddressOut

log = logging.getLogger("planner.address")

# Nominatim отдаёт ближайший объект, а он бывает и в полукилометре. Дальше этих расстояний, в метрах,
# номер дома, улица и название района к точке уже не относятся.
_HOUSE_REACH_M = 30.0
_STREET_REACH_M = 100.0
_AREA_REACH_M = 300.0

# Части адреса, которые заменяют улицу, от мелких к крупным.
_AREA_KEYS = ("square", "city_block", "residential", "neighbourhood", "quarter", "suburb")

_LOCK = "address:lock"
_PAUSE = "address:pause"
_LOCK_POLL_S = 0.1
_MAX_PAUSE_S = 3600
_BUSY_RETRY_S = 2
_METERS_PER_DEGREE = 111_195.0


class _HideCoordinates(logging.Filter):
    """Журналы веб-сервера и httpx пишут адрес запроса целиком: точка старта, часто это дом
    человека, оказалась бы рядом с его IP-адресом."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(self._cut(arg) for arg in record.args)
        return True

    @staticmethod
    def _cut(arg: Any) -> Any:
        text = str(arg) if isinstance(arg, str | httpx.URL) else ""
        path, _, query = text.partition("?")
        return path if query and path.endswith(("/destinations/address", "/reverse")) else arg


for _name in ("uvicorn.access", "httpx"):
    logging.getLogger(_name).addFilter(_HideCoordinates())


def _new_client() -> httpx.AsyncClient:
    return httpx.AsyncClient()


def _distance_m(geometry: dict, lat: float, lon: float) -> float:
    """Расстояние от точки до объекта; внутри него — ноль."""
    scale = (_METERS_PER_DEGREE * math.cos(math.radians(lat)), _METERS_PER_DEGREE)
    local = shapely.transform(
        shapely.from_geojson(json.dumps(geometry)), lambda xy: (xy - (lon, lat)) * scale
    )
    return float(shapely.distance(local, shapely.Point(0, 0)))


def parse_address(data: Any, lat: float, lon: float) -> str | None:
    """Адрес из ответа Nominatim. None — рядом ничего нет; ValueError — ответ не по формату."""
    try:
        # Так, с кодом 200, он отвечает о точке, вокруг которой данных нет.
        if data.get("error") == "Unable to geocode":
            return None
        parts = data["address"]
        distance_m = _distance_m(data["geojson"], lat, lon)
        road, house = parts.get("road"), parts.get("house_number")
    except (AttributeError, KeyError, TypeError, shapely.errors.ShapelyError) as exc:
        raise ValueError(f"unexpected nominatim response: {type(exc).__name__}") from exc
    if road and distance_m <= _STREET_REACH_M:
        return f"{road}, {house}" if house and distance_m <= _HOUSE_REACH_M else road
    if distance_m <= _AREA_REACH_M:
        return next((parts[key] for key in _AREA_KEYS if parts.get(key)), None)
    return None


def _unavailable(retry_after_s: float) -> OverloadedError:
    return OverloadedError("Address lookup is unavailable, try again later", max(1, math.ceil(retry_after_s)))


async def _take_turn(token: str, ttl_s: float) -> None:
    """Ждёт очереди к источнику. Без Redis общего темпа не удержать, поэтому это тоже отказ."""
    cache = get_cache()
    deadline = time.monotonic() + get_settings().geocoding_max_wait_s
    while True:
        paused_until = await cache.get_json(_PAUSE)
        if paused_until is not None:
            raise _unavailable(paused_until - time.time())
        taken = await cache.acquire(_LOCK, token, ttl_s)
        if taken:
            return
        if taken is None or time.monotonic() >= deadline:
            raise _unavailable(_BUSY_RETRY_S)
        await asyncio.sleep(_LOCK_POLL_S)


def _pause_s(error: Exception) -> int:
    """На сколько секунд отложить обращения после сбоя."""
    pause_s = get_settings().geocoding_cooldown_s
    if isinstance(error, httpx.HTTPStatusError):
        if error.response.status_code == httpx.codes.FORBIDDEN:
            # Доступ закрыт: частые повторы только продлят запрет.
            return _MAX_PAUSE_S
        retry_after = error.response.headers.get("Retry-After", "")
        if retry_after.isascii() and retry_after.isdigit():
            return max(pause_s, min(int(retry_after), _MAX_PAUSE_S))
    return pause_s


async def _request_address(lat: float, lon: float) -> str | None:
    settings = get_settings()
    # Почта из общего контакта этому источнику не нужна, адрес сайта — можно.
    contact = settings.source_contact
    suffix = f" ({contact})" if contact and "@" not in contact else ""
    # Таймаут httpx отсчитывается заново на каждую порцию ответа, поэтому общий срок — отдельно.
    async with asyncio.timeout(settings.geocoding_timeout_s), _new_client() as http:
        response = await http.get(
            f"{settings.geocoding_url.rstrip('/')}/reverse",
            params={
                "format": "jsonv2",
                "lat": f"{lat:.4f}",
                "lon": f"{lon:.4f}",
                "zoom": 18,
                # Только дома и улицы: иначе вместо дома приходит кафе в нём, часто без номера.
                "layer": "address",
                "addressdetails": 1,
                # Без перевода приходит местное название: русские улицы часто не помечены как русские.
                "accept-language": "ru",
                # По контуру видно, далеко ли объект; упрощение примерно до 5 м.
                "polygon_geojson": 1,
                "polygon_threshold": 0.00005,
            },
            headers={"User-Agent": f"travel-planner-geocoding/0.1{suffix}"},
            timeout=settings.geocoding_timeout_s,
        )
    response.raise_for_status()
    return parse_address(response.json(), lat, lon)


async def find_address(lat: float, lon: float) -> AddressOut:
    """Адрес точки: из Redis, а при промахе — от источника."""
    settings = get_settings()
    # 4 знака после запятой — до 11 м. Источник спрашивают о той же округлённой точке: ответ
    # не зависит от того, кто из соседей спросил первым.
    lat, lon = round(lat, 4), round(lon, 4)
    key = f"address:v1:{lat:.4f},{lon:.4f}"
    cache = get_cache()

    def answer(address: str | None) -> AddressOut:
        return AddressOut(address=address, attribution=settings.geocoding_attribution)

    cached = await cache.get_json(key)
    if cached is not None:
        return answer(cached["address"])
    if not settings.geocoding_enabled or not settings.geocoding_url:
        raise _unavailable(_MAX_PAUSE_S)

    interval_s = settings.geocoding_interval_s
    token = uuid.uuid4().hex
    # Срок замка — на случай, если процесс погибнет, не освободив его.
    await _take_turn(token, interval_s + settings.geocoding_timeout_s + 1)
    started = None
    try:
        # Пока запрос ждал, ту же точку мог узнать другой.
        cached = await cache.get_json(key)
        if cached is not None:
            return answer(cached["address"])
        started = time.monotonic()
        address = await _request_address(lat, lon)
        await cache.set_json(key, {"address": address}, settings.geocoding_cache_ttl_s)
        return answer(address)
    except (httpx.HTTPError, TimeoutError, ValueError) as exc:
        # Текст ошибки httpx содержит координаты, поэтому в журнал идут только её вид и код.
        code = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else ""
        log.warning("address lookup failed: %s %s", type(exc).__name__, code)
        pause_s = _pause_s(exc)
        await cache.set_json(_PAUSE, time.time() + pause_s, pause_s)
        raise _unavailable(pause_s) from exc
    finally:
        # Замок держится весь запрос и ещё до конца паузы между запросами.
        keep_s = interval_s - (time.monotonic() - started) if started is not None else 0
        await cache.release(_LOCK, token, keep_s)
