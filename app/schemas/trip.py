import uuid
from datetime import date, time
from typing import Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from app.schemas.catalog import PlaceOut

# Ограничение на размер одной пачки синхронизации.
MAX_SYNC_BATCH = 500


class TripData(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    title: str = Field(min_length=1, max_length=200)
    description: str | None = None
    start_date: date
    end_date: date
    cover_url: str | None = Field(default=None, max_length=1000)
    updated_at: AwareDatetime
    deleted_at: AwareDatetime | None = None

    @model_validator(mode="after")
    def check_dates(self) -> Self:
        if self.end_date < self.start_date:
            raise ValueError("end_date must not be earlier than start_date")
        return self


class TripItemData(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    trip_id: uuid.UUID
    place_id: uuid.UUID | None = None
    custom_title: str | None = Field(default=None, max_length=300)
    custom_lat: float | None = Field(default=None, ge=-90, le=90)
    custom_lon: float | None = Field(default=None, ge=-180, le=180)
    day_index: int = Field(ge=0, le=365)
    position: int = Field(ge=0)
    start_time: time | None = None
    duration_min: int | None = Field(default=None, ge=0, le=1440)
    updated_at: AwareDatetime
    deleted_at: AwareDatetime | None = None


class TripNoteData(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    trip_id: uuid.UUID
    item_id: uuid.UUID | None = None
    text: str = Field(default="", max_length=20000)
    photos: list[str] = Field(default_factory=list, max_length=50)
    created_at: AwareDatetime
    updated_at: AwareDatetime
    deleted_at: AwareDatetime | None = None


class SyncRequest(BaseModel):
    # Последний номер изменения, который клиент уже получил; 0 — первая синхронизация.
    cursor: int = Field(default=0, ge=0)
    trips: list[TripData] = Field(default_factory=list, max_length=MAX_SYNC_BATCH)
    items: list[TripItemData] = Field(default_factory=list, max_length=MAX_SYNC_BATCH)
    notes: list[TripNoteData] = Field(default_factory=list, max_length=MAX_SYNC_BATCH)


class SyncRejection(BaseModel):
    entity: str
    id: uuid.UUID
    reason: str


class SyncResponse(BaseModel):
    cursor: int
    trips: list[TripData]
    items: list[TripItemData]
    notes: list[TripNoteData]
    # Места, на которые ссылаются вернувшиеся пункты: клиент сохраняет их для офлайна.
    places: list[PlaceOut]
    rejected: list[SyncRejection]


class TripSummary(TripData):
    items_count: int


class TripDetail(BaseModel):
    trip: TripData
    items: list[TripItemData]
    notes: list[TripNoteData]
    places: list[PlaceOut]
