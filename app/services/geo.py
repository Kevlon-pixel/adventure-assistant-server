from math import asin, cos, radians, sin, sqrt

from sqlalchemy import func

from app.core.types import Profile

EARTH_RADIUS_M = 6_371_008.8

# Средние скорости и коэффициент извилистости: дорога длиннее прямой примерно на треть.
# Используются там, где точный маршрутизатор избыточен или недоступен.
SPEED_KMH = {Profile.foot: 4.8, Profile.car: 45.0}
DETOUR_FACTOR = 1.3


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Расстояние по дуге большого круга в метрах."""
    phi1, phi2 = radians(lat1), radians(lat2)
    d_phi = phi2 - phi1
    d_lambda = radians(lon2 - lon1)
    a = sin(d_phi / 2) ** 2 + cos(phi1) * cos(phi2) * sin(d_lambda / 2) ** 2
    return 2 * EARTH_RADIUS_M * asin(sqrt(a))


def estimate_travel(
    lat1: float, lon1: float, lat2: float, lon2: float, profile: Profile
) -> tuple[float, float]:
    """Оценка пути между точками без маршрутизатора: (метры по дороге, секунды)."""
    distance_m = haversine_m(lat1, lon1, lat2, lon2) * DETOUR_FACTOR
    duration_s = distance_m / (SPEED_KMH[profile] * 1000 / 3600)
    return distance_m, duration_s


def geog_point(lat: float, lon: float):
    """Точка в виде geography для запросов PostGIS."""
    return func.ST_GeogFromText(f"SRID=4326;POINT({lon} {lat})")
