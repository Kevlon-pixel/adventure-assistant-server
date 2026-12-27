import asyncio
import hashlib
import logging
import time
import uuid
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from itertools import pairwise
from typing import Any

import httpx
import shapely
from geoalchemy2.shape import from_shape, to_shape
from shapely.geometry import LineString as ShapelyLineString
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.cache import get_cache
from app.core.config import get_settings
from app.core.types import Profile
from app.models.trip import Route
from app.schemas.catalog import GeoPoint
from app.schemas.routing import LineString, RouteLeg, RouteOut
from app.services.geo import estimate_travel, haversine_m

log = logging.getLogger("planner.routing")

OWN = "own"
EXTERNAL = "external"
OWN_ATTRIBUTION = "© OpenStreetMap contributors"

# Сколько ждать своего OSRM, чтобы узнать версию карты: он рядом и отвечает за миллисекунды.
_VERSION_TIMEOUT_S = 1.0

# Замок держит тот, кто сейчас обращается к внешнему серверу; пауза запрещает обращаться всем.
_EXTERNAL_LOCK = "routing:external:lock"
_EXTERNAL_PAUSE = "routing:external:pause"
_LOCK_POLL_S = 0.1
_MAX_PAUSE_S = 3600

# Граница выгрузки Geofabrik, упрощённая примерно до 500 м. Прямоугольник не годится:
# в него попадают приграничные города Литвы и Польши, дорог которых в выгрузке нет.
_KALININGRAD_REGION = (
    "POLYGON (("
    "22.471 55.046, 22.589 55.071, 22.598 55.024, 22.626 55.005, 22.653 54.966, 22.665 54.969, "
    "22.659 54.982, 22.678 54.988, 22.691 54.972, 22.707 54.974, 22.727 54.964, 22.743 54.940, "
    "22.767 54.936, 22.750 54.925, 22.755 54.919, 22.783 54.926, 22.794 54.905, 22.820 54.913, "
    "22.847 54.898, 22.856 54.887, 22.841 54.864, 22.870 54.854, 22.860 54.839, 22.876 54.835, "
    "22.877 54.821, 22.887 54.815, 22.875 54.805, 22.879 54.790, 22.855 54.789, 22.860 54.777, "
    "22.845 54.766, 22.814 54.766, 22.809 54.757, 22.817 54.755, 22.808 54.747, 22.779 54.749, "
    "22.745 54.729, 22.741 54.718, 22.750 54.706, 22.731 54.696, 22.727 54.685, 22.741 54.675, "
    "22.733 54.667, 22.758 54.653, 22.744 54.644, 22.750 54.630, 22.729 54.622, 22.721 54.606, "
    "22.685 54.586, 22.715 54.564, 22.682 54.533, 22.685 54.519, 22.700 54.507, 22.703 54.454, "
    "22.737 54.444, 22.768 54.386, 22.792 54.362, 22.316 54.340, 22.225 54.343, 21.446 54.317, "
    "21.434 54.326, 21.261 54.328, 20.951 54.356, 20.693 54.371, 20.631 54.365, 20.584 54.377, "
    "20.332 54.400, 19.647 54.452, 19.408 54.612, 19.509 54.684, 19.585 54.773, 19.574 54.869, "
    "19.589 54.955, 19.635 55.025, 19.728 55.107, 19.822 55.146, 19.921 55.164, 20.201 55.166, "
    "20.398 55.186, 20.654 55.390, 20.954 55.282, 21.099 55.257, 21.272 55.246, 21.384 55.295, "
    "21.432 55.253, 21.450 55.222, 21.502 55.188, 21.570 55.199, 21.650 55.182, 21.710 55.152, "
    "21.723 55.134, 21.778 55.120, 21.816 55.120, 21.849 55.098, 21.917 55.082, 21.965 55.075, "
    "21.998 55.088, 22.033 55.085, 22.041 55.077, 22.032 55.055, 22.038 55.043, 22.076 55.026, "
    "22.120 55.029, 22.133 55.047, 22.159 55.057, 22.291 55.066, 22.471 55.046"
    "))"
)

_http: httpx.AsyncClient | None = None


def _client() -> httpx.AsyncClient:
    global _http
    if _http is None:
        _http = httpx.AsyncClient()
    return _http


async def close_http() -> None:
    global _http
    if _http is not None:
        await _http.aclose()
    _http = None


def waypoints_hash(points: list[GeoPoint]) -> str:
    # 5 знаков после запятой — около метра: точки, отличающиеся меньше, дают один маршрут.
    raw = ";".join(f"{p.lat:.5f},{p.lon:.5f}" for p in points)
    return hashlib.sha256(raw.encode()).hexdigest()


@lru_cache
def _region(wkt: str) -> shapely.Geometry:
    return shapely.from_wkt(wkt or _KALININGRAD_REGION)


def in_own_region(points: list[GeoPoint]) -> bool:
    region = _region(get_settings().osrm_region)
    return all(region.covers(shapely.Point(p.lon, p.lat)) for p in points)


def _too_far(profile: Profile, points: list[GeoPoint]) -> bool:
    settings = get_settings()
    limit_km = settings.route_max_foot_km if profile is Profile.foot else settings.route_max_car_km
    return sum(haversine_m(a.lat, a.lon, b.lat, b.lon) for a, b in pairwise(points)) > limit_km * 1000


def _parse_route(profile: Profile, points: list[GeoPoint], data: Any, attribution: str) -> RouteOut | None:
    """Разбирает ответ OSRM. None — пути нет или точка вне карты; ValueError — ответ не по формату."""
    try:
        if data["code"] != "Ok":
            log.warning("osrm returned no route: %s", data["code"])
            return None
        # OSRM притягивает точку к ближайшей своей дороге, как бы далеко та ни была.
        snap_m = max(float(waypoint["distance"]) for waypoint in data["waypoints"])
        if snap_m > get_settings().route_max_snap_m:
            log.info("osrm has no road near a waypoint: %.0f m", snap_m)
            return None
        route = data["routes"][0]
        result = RouteOut(
            profile=profile,
            distance_m=route["distance"],
            duration_s=route["duration"],
            geometry=LineString(coordinates=route["geometry"]["coordinates"]),
            legs=[RouteLeg(distance_m=leg["distance"], duration_s=leg["duration"]) for leg in route["legs"]],
            approximate=False,
            attribution=attribution,
        )
    except (KeyError, IndexError, TypeError) as exc:
        raise ValueError(f"unexpected osrm response: {exc!r}") from exc
    if len(result.legs) != len(points) - 1 or len(result.geometry.coordinates) < 2:
        raise ValueError("unexpected osrm response: incomplete route")
    return result


def _map_version(data: dict) -> str:
    """Версия карты из ответа OSRM. Пустая строка — граф собран без пометки."""
    return str(data.get("data_version") or "")


async def _request_route(
    base_url: str,
    profile: Profile,
    points: list[GeoPoint],
    timeout_s: float,
    attribution: str,
    headers: dict[str, str] | None = None,
) -> tuple[RouteOut, str] | None:
    """Маршрут и версия карты, по которой он построен."""
    coords = ";".join(f"{p.lon:.6f},{p.lat:.6f}" for p in points)
    url = f"{base_url.rstrip('/')}/route/v1/{profile.value}/{coords}"
    # Таймаут httpx отсчитывается заново на каждую порцию ответа, поэтому общий срок — отдельно.
    async with asyncio.timeout(timeout_s):
        response = await _client().get(
            url, params={"overview": "full", "geometries": "geojson"}, headers=headers, timeout=timeout_s
        )
    # Код 400 OSRM отвечает и тогда, когда пути между точками нет.
    if response.status_code != httpx.codes.BAD_REQUEST:
        response.raise_for_status()
    data = response.json()
    route = _parse_route(profile, points, data, attribution)
    return (route, _map_version(data)) if route is not None else None


def _osrm_base_url(profile: Profile) -> str:
    settings = get_settings()
    return settings.osrm_foot_url if profile is Profile.foot else settings.osrm_car_url


def served_by_own(profile: Profile, points: list[GeoPoint]) -> bool:
    """Строит ли этот маршрут свой OSRM. Остальные достаются внешнему серверу, по одному за раз."""
    return bool(_osrm_base_url(profile)) and in_own_region(points)


async def _running_map_version(profile: Profile, point: GeoPoint) -> str | None:
    """Версия карты, с которой сейчас работает свой OSRM. None — он не настроен или не отвечает.
    Спрашивается у него самого: файлы на диске обновляются раньше, чем он перезапустится."""
    base_url = _osrm_base_url(profile)
    if not base_url:
        return None
    url = f"{base_url.rstrip('/')}/nearest/v1/{profile.value}/{point.lon:.6f},{point.lat:.6f}"
    try:
        async with asyncio.timeout(_VERSION_TIMEOUT_S):
            response = await _client().get(url, timeout=_VERSION_TIMEOUT_S)
        response.raise_for_status()
        return _map_version(response.json())
    except (httpx.HTTPError, TimeoutError, ValueError, AttributeError) as exc:
        log.warning("osrm version request failed: %r", exc)
        return None


async def fetch_osrm_route(profile: Profile, points: list[GeoPoint]) -> tuple[RouteOut, str] | None:
    """Маршрут от своего OSRM и версия его карты. None — он не настроен, недоступен или не нашёл путь."""
    settings = get_settings()
    base_url = _osrm_base_url(profile)
    if not base_url:
        return None
    try:
        return await _request_route(base_url, profile, points, settings.osrm_timeout_s, OWN_ATTRIBUTION)
    except (httpx.HTTPError, TimeoutError, ValueError) as exc:
        log.warning("osrm request failed: %r", exc)
        return None


async def _take_external_turn(token: str, ttl_s: float) -> bool:
    """Ждёт очереди к внешнему серверу. False — очередь длинная, объявлена пауза или Redis
    недоступен: без общего замка частоту не удержать."""
    cache = get_cache()
    deadline = time.monotonic() + get_settings().external_routing_max_wait_s
    while await cache.get_json(_EXTERNAL_PAUSE) is None:
        taken = await cache.acquire(_EXTERNAL_LOCK, token, ttl_s)
        if taken or taken is None:
            return bool(taken)
        if time.monotonic() >= deadline:
            return False
        await asyncio.sleep(_LOCK_POLL_S)
    return False


def _pause_s(error: Exception) -> int:
    """На сколько секунд отложить обращения после сбоя."""
    pause_s = get_settings().external_routing_cooldown_s
    if isinstance(error, httpx.HTTPStatusError):
        retry_after = error.response.headers.get("Retry-After", "")
        if retry_after.isascii() and retry_after.isdigit():
            return max(pause_s, min(int(retry_after), _MAX_PAUSE_S))
    return pause_s


async def fetch_external_route(profile: Profile, points: list[GeoPoint]) -> RouteOut | None:
    """Маршрут от внешнего сервера. None — он отключён, занят, недоступен или не нашёл путь."""
    settings = get_settings()
    base_url = (
        settings.external_routing_foot_url if profile is Profile.foot else settings.external_routing_car_url
    )
    if not settings.external_routing_enabled or not base_url:
        return None
    interval_s, timeout_s = settings.external_routing_interval_s, settings.external_routing_timeout_s
    contact = f" ({settings.source_contact})" if settings.source_contact else ""
    token = uuid.uuid4().hex
    # Срок замка — на случай, если процесс погибнет, не освободив его.
    if not await _take_external_turn(token, interval_s + timeout_s + 1):
        log.info("external routing is busy")
        return None
    started = time.monotonic()
    try:
        built = await _request_route(
            base_url,
            profile,
            points,
            timeout_s,
            settings.external_routing_attribution,
            headers={"User-Agent": f"travel-planner-routing/0.1{contact}"},
        )
        return built[0] if built is not None else None
    except (httpx.HTTPError, TimeoutError, ValueError) as exc:
        log.warning("external routing failed: %r", exc)
        await get_cache().set_json(_EXTERNAL_PAUSE, True, _pause_s(exc))
        return None
    finally:
        # Замок держится весь запрос (соединение одно) и ещё до конца паузы между запросами.
        await get_cache().release(_EXTERNAL_LOCK, token, interval_s - (time.monotonic() - started))


def straight_line_route(profile: Profile, points: list[GeoPoint]) -> RouteOut:
    """Запасной вариант: отрезки по прямой с оценкой длины и времени."""
    legs = []
    for a, b in pairwise(points):
        distance_m, duration_s = estimate_travel(a.lat, a.lon, b.lat, b.lon, profile)
        legs.append(RouteLeg(distance_m=round(distance_m, 1), duration_s=round(duration_s, 1)))
    return RouteOut(
        profile=profile,
        distance_m=round(sum(leg.distance_m for leg in legs), 1),
        duration_s=round(sum(leg.duration_s for leg in legs), 1),
        geometry=LineString(coordinates=[[p.lon, p.lat] for p in points]),
        legs=legs,
        approximate=True,
    )


def _stored_route(profile: Profile, stored: Route) -> RouteOut:
    own = stored.source == OWN
    return RouteOut(
        profile=profile,
        distance_m=stored.distance_m,
        duration_s=stored.duration_s,
        geometry=LineString(coordinates=[list(c) for c in to_shape(stored.geometry).coords]),
        legs=[RouteLeg(**leg) for leg in stored.legs],
        approximate=False,
        attribution=OWN_ATTRIBUTION if own else get_settings().external_routing_attribution,
    )


async def _is_current(profile: Profile, points: list[GeoPoint], source: str, map_version: str | None) -> bool:
    """Построен ли маршрут по той карте, с которой сейчас работает свой OSRM. Пока он не отвечает,
    сравнить не с чем и обновить нечем — годится прежний маршрут."""
    if source != OWN:
        return True
    running = await _running_map_version(profile, points[0])
    return running is None or running == map_version


async def build_route(session: AsyncSession, profile: Profile, points: list[GeoPoint]) -> RouteOut:
    """Маршрут через точки по порядку: Redis, таблица routes, свой OSRM в его регионе, внешний сервер."""
    if _too_far(profile, points):
        return straight_line_route(profile, points)

    # Проверка токена уже прочитала пользователя и держит соединение с базой. Дальше запрос ждёт
    # Redis и маршрутизатор, поэтому оно возвращается в пул сейчас и после каждого обращения к базе.
    await session.commit()

    settings = get_settings()
    own_region = in_own_region(points)
    key_hash = waypoints_hash(points)
    # Граница своего региона настраивается, поэтому входит в ключ.
    cache_key = f"route:v3:{profile.value}:{'own' if own_region else 'world'}:{key_hash}"
    cache = get_cache()

    cached = await cache.get_json(cache_key)
    if cached is not None and await _is_current(profile, points, cached["source"], cached["map_version"]):
        return RouteOut.model_validate(cached["route"])

    stored = await session.scalar(
        select(Route).where(Route.profile == profile.value, Route.waypoints_hash == key_hash)
    )
    await session.commit()
    if stored is not None and stored.source == OWN and not own_region:
        # Регион с тех пор изменили: маршрут построен по карте, где этих мест нет.
        stored = None

    now = datetime.now(UTC)
    if (
        stored is not None
        and stored.expires_at > now
        and await _is_current(profile, points, stored.source, stored.map_version)
    ):
        result = _stored_route(profile, stored)
        source, map_version, expires_at = stored.source, stored.map_version, stored.expires_at
    else:
        source, map_version = OWN, None
        built = await fetch_osrm_route(profile, points) if own_region else None
        if built is not None:
            result, map_version = built
        else:
            source = EXTERNAL
            result = await fetch_external_route(profile, points)
        if result is None:
            # Ни прежний, ни приближённый маршрут в кэш не попадает: следующий запрос попробует снова.
            return (
                _stored_route(profile, stored) if stored is not None else straight_line_route(profile, points)
            )
        now = datetime.now(UTC)
        expires_at = now + timedelta(days=settings.route_ttl_days)
        values = {
            "distance_m": result.distance_m,
            "duration_s": result.duration_s,
            "geometry": from_shape(ShapelyLineString(result.geometry.coordinates), srid=4326),
            "legs": [leg.model_dump() for leg in result.legs],
            "source": source,
            "map_version": map_version,
            "created_at": now,
            "expires_at": expires_at,
        }
        await session.execute(
            insert(Route)
            .values(profile=profile.value, waypoints_hash=key_hash, **values)
            .on_conflict_do_update(index_elements=["profile", "waypoints_hash"], set_=values)
        )
        await session.commit()

    ttl_s = min(settings.route_cache_ttl_s, int((expires_at - now).total_seconds()))
    if ttl_s > 0:
        entry = {"source": source, "map_version": map_version, "route": result.model_dump(mode="json")}
        await cache.set_json(cache_key, entry, ttl_s)
    return result
