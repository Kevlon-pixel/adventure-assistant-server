import hashlib
import logging
from itertools import pairwise

import httpx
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
from app.services.geo import estimate_travel

log = logging.getLogger("planner.routing")

_http: httpx.AsyncClient | None = None


def _client() -> httpx.AsyncClient:
    global _http
    if _http is None:
        _http = httpx.AsyncClient(timeout=get_settings().osrm_timeout_s)
    return _http


async def close_http() -> None:
    global _http
    if _http is not None:
        await _http.aclose()
    _http = None


def _osrm_base_url(profile: Profile) -> str:
    settings = get_settings()
    return settings.osrm_foot_url if profile is Profile.foot else settings.osrm_car_url


def waypoints_hash(points: list[GeoPoint]) -> str:
    # 5 знаков после запятой — около метра: точки, отличающиеся меньше, дают один маршрут.
    raw = ";".join(f"{p.lat:.5f},{p.lon:.5f}" for p in points)
    return hashlib.sha256(raw.encode()).hexdigest()


async def fetch_osrm_route(profile: Profile, points: list[GeoPoint]) -> RouteOut | None:
    """Запрашивает маршрут у OSRM. None — маршрутизатор не настроен, недоступен или не нашёл путь."""
    base_url = _osrm_base_url(profile)
    if not base_url:
        return None
    coords = ";".join(f"{p.lon:.6f},{p.lat:.6f}" for p in points)
    url = f"{base_url}/route/v1/{profile.value}/{coords}"
    try:
        response = await _client().get(url, params={"overview": "full", "geometries": "geojson"})
        response.raise_for_status()
        data = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        log.warning("osrm request failed: %s", exc)
        return None
    if data.get("code") != "Ok" or not data.get("routes"):
        log.warning("osrm returned no route: %s", data.get("code"))
        return None
    route = data["routes"][0]
    return RouteOut(
        profile=profile,
        distance_m=route["distance"],
        duration_s=route["duration"],
        geometry=LineString(coordinates=route["geometry"]["coordinates"]),
        legs=[RouteLeg(distance_m=leg["distance"], duration_s=leg["duration"]) for leg in route["legs"]],
        approximate=False,
    )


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


async def build_route(session: AsyncSession, profile: Profile, points: list[GeoPoint]) -> RouteOut:
    """Маршрут через точки по порядку. Сначала Redis, затем таблица routes, затем OSRM."""
    key_hash = waypoints_hash(points)
    cache_key = f"route:{profile.value}:{key_hash}"
    cache = get_cache()

    cached = await cache.get_json(cache_key)
    if cached is not None:
        return RouteOut.model_validate(cached)

    stored = await session.scalar(
        select(Route).where(Route.profile == profile.value, Route.waypoints_hash == key_hash)
    )
    if stored is not None:
        result = RouteOut(
            profile=profile,
            distance_m=stored.distance_m,
            duration_s=stored.duration_s,
            geometry=LineString(coordinates=[list(c) for c in to_shape(stored.geometry).coords]),
            legs=[RouteLeg(**leg) for leg in stored.legs],
            approximate=False,
        )
    else:
        result = await fetch_osrm_route(profile, points)
        if result is None:
            # Приближённый маршрут не сохраняется: когда OSRM поднимется, нужен настоящий.
            return straight_line_route(profile, points)
        await session.execute(
            insert(Route)
            .values(
                profile=profile.value,
                waypoints_hash=key_hash,
                distance_m=result.distance_m,
                duration_s=result.duration_s,
                geometry=from_shape(ShapelyLineString(result.geometry.coordinates), srid=4326),
                legs=[leg.model_dump() for leg in result.legs],
            )
            .on_conflict_do_nothing(index_elements=["profile", "waypoints_hash"])
        )
        await session.commit()

    await cache.set_json(cache_key, result.model_dump(mode="json"), get_settings().route_cache_ttl_s)
    return result
