import uuid
from datetime import datetime
from typing import Annotated, Self

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

from app.core.types import AreaStage, AreaStatus, HotelKind, SourceFailure
from app.schemas.trip import MAX_INTEGER, Text


def _label(value: str) -> str:
    label = " ".join(value.split())
    if not label:
        raise ValueError("must not be blank")
    return label


class AreaRequest(BaseModel):
    """Направление справочника либо своя точка с названием."""

    destination_id: int | None = Field(default=None, ge=1, le=MAX_INTEGER)
    lat: float | None = Field(default=None, ge=-90, le=90)
    lon: float | None = Field(default=None, ge=-180, le=180)
    name: Annotated[Text, AfterValidator(_label)] | None = Field(default=None, max_length=200)

    @model_validator(mode="after")
    def check_target(self) -> Self:
        point = (self.lat, self.lon, self.name)
        by_point = self.destination_id is None and None not in point
        by_destination = self.destination_id is not None and point == (None, None, None)
        if not (by_point or by_destination):
            raise ValueError("either destination_id or lat, lon and name are required")
        return self


class AreaOut(BaseModel):
    """Область загрузки мест: круг вокруг направления и состояние его загрузки."""

    id: uuid.UUID
    destination_id: int | None
    name: str
    lat: float
    lon: float
    radius_km: float
    status: AreaStatus
    # Только пока область загружается.
    stage: AreaStage | None
    places_count: int
    hotels_count: int
    # Когда места последний раз загружены из источников.
    updated_at: datetime | None
    # Через сколько секунд сервер сам повторит попытку. null — повтор не назначен.
    retry_after_s: int | None
    # Причина последней неудачи, пока места не загружены.
    error: SourceFailure | None


class HotelOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    kind: HotelKind
    lat: float
    lon: float
    address: str | None
    stars: int | None


class HotelPage(BaseModel):
    items: list[HotelOut]
    total: int
