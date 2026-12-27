import uuid
from datetime import time
from typing import Self

from pydantic import BaseModel, Field, model_validator

from app.core.types import Pace, Profile
from app.schemas.catalog import GeoPoint, PlaceOut
from app.schemas.routing import PlanDay, RouteLeg
from app.schemas.trip import MAX_TRIP_DESTINATIONS, Latitude, Longitude, Text

# Сколько дней можно подобрать за один запрос — на всю поездку, а не на город.
MAX_PLAN_DAYS = 30


class TripPlanDestination(BaseModel):
    """Город поездки: круг, в котором подбираются места, и точка, с которой начинается день."""

    # Область загрузки мест. null — места берутся из каталога без проверки готовности.
    area_id: uuid.UUID | None = None
    name: Text = Field(min_length=1, max_length=400)
    lat: Latitude
    lon: Longitude
    radius_km: float = Field(gt=0, le=300, allow_inf_nan=False)
    days: int = Field(ge=1, le=MAX_PLAN_DAYS)
    # Отель или точка на карте. null — день начинается с первого места и заканчивается последним.
    start: GeoPoint | None = None


class TripPlanRequest(BaseModel):
    destinations: list[TripPlanDestination] = Field(min_length=1, max_length=MAX_TRIP_DESTINATIONS)
    # Если не задано, берутся интересы из профиля пользователя.
    interests: list[Text] | None = Field(default=None, max_length=50)
    # Места, которые пользователь выбрал сам: они ставятся в план раньше остальных.
    include_place_ids: list[uuid.UUID] = Field(default=[], max_length=20)
    profile: Profile = Profile.foot
    pace: Pace = Pace.normal
    day_start: time = time(10, 0)

    @model_validator(mode="after")
    def check_days(self) -> Self:
        if sum(destination.days for destination in self.destinations) > MAX_PLAN_DAYS:
            raise ValueError(f"trip must not be longer than {MAX_PLAN_DAYS} days")
        return self


class TripPlanDay(PlanDay):
    """День поездки. `distance_m` и `duration_min` включают путь от старта и обратно, если старт задан;
    без него дорога до первого места — ноль."""

    # Номер города в запросе.
    destination_index: int
    # Возвращение от последнего места к точке старта. null — день пуст или старт не задан.
    return_leg: RouteLeg | None
    # True — расстояния и время оценены по прямой, а не построены по дорогам.
    approximate: bool


class UncoveredInterests(BaseModel):
    """Интересы, для которых в городе не нашлось места или оно не поместилось по времени."""

    destination_index: int
    interests: list[str]


class Highlight(BaseModel):
    """Выдающееся место города, которого нет в плане."""

    destination_index: int
    place: PlaceOut


class TripPlanOut(BaseModel):
    profile: Profile
    # День каждого города по порядку поездки, в том числе пустые.
    days: list[TripPlanDay]
    # Только города, где представлены не все интересы.
    uncovered_interests: list[UncoveredInterests]
    # По городам, внутри города — от самых известных.
    highlights: list[Highlight]
    # Места из `include_place_ids`, которые не поместились или недоступны.
    unplaced_place_ids: list[uuid.UUID]


class AreasNotReady(BaseModel):
    """Ответ 409: места этих областей ещё не загружены."""

    detail: str
    area_ids: list[uuid.UUID]
