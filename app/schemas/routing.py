import uuid
from datetime import time

from pydantic import BaseModel, Field

from app.core.types import Pace, Profile
from app.schemas.catalog import GeoPoint, PlaceOut
from app.schemas.text import Text


class RouteRequest(BaseModel):
    profile: Profile = Profile.foot
    points: list[GeoPoint] = Field(min_length=2, max_length=50)


class RouteLeg(BaseModel):
    distance_m: float
    duration_s: float


class LineString(BaseModel):
    type: str = "LineString"
    # Пары [долгота, широта], как принято в GeoJSON.
    coordinates: list[list[float]]


class RouteOut(BaseModel):
    profile: Profile
    distance_m: float
    duration_s: float
    geometry: LineString
    legs: list[RouteLeg]
    # True — построить по дорогам не удалось, отрезки проведены по прямой с оценкой времени.
    approximate: bool
    # Подпись источника, которую приложение обязано показать. У приближённого маршрута её нет.
    attribution: str | None = None


class PlanRequest(BaseModel):
    start: GeoPoint
    days: int = Field(ge=1, le=14)
    # Если не задано, берутся интересы из профиля пользователя.
    interests: list[Text] | None = Field(default=None, max_length=50)
    profile: Profile = Profile.foot
    pace: Pace = Pace.normal
    day_start: time = time(10, 0)
    radius_km: float | None = Field(default=None, gt=0, le=300)
    exclude_place_ids: list[uuid.UUID] = Field(default_factory=list, max_length=500)


class PlanStop(BaseModel):
    place: PlaceOut
    start_time: time
    duration_min: int
    # Переезд от предыдущей точки (для первой — от места старта).
    travel_distance_m: float
    travel_duration_s: float


class PlanDay(BaseModel):
    day_index: int
    stops: list[PlanStop]
    distance_m: float
    duration_min: int


class PlanOut(BaseModel):
    profile: Profile
    days: list[PlanDay]
