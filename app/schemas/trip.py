import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from typing import Annotated, Any, Literal, Self

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    ValidationError,
    ValidatorFunctionWrapHandler,
    WrapValidator,
    model_validator,
)

from app.core.types import Profile
from app.schemas.catalog import PlaceOut
from app.schemas.text import Text

# Ограничение на размер одной пачки синхронизации.
MAX_SYNC_BATCH = 500

# Сколько городов может быть в одной поездке.
MAX_TRIP_DESTINATIONS = 20

# Границы целочисленных столбцов PostgreSQL: число за ними база не примет.
MAX_INTEGER = 2**31 - 1
MAX_BIGINT = 2**63 - 1


def _storable_timestamp(value: datetime) -> datetime:
    # База хранит время в UTC, а на краях календаря время с поясом в UTC не выражается.
    try:
        utc = value.astimezone(UTC).replace(tzinfo=None)
    except OverflowError:
        raise ValueError("is out of range in UTC") from None
    # Крайние значения asyncpg записывает как бесконечность, а читает уже без пояса:
    # такая строка сохранилась бы, но ломала каждый следующий ответ.
    if utc in (datetime.min, datetime.max):
        raise ValueError("is out of range")
    return value


Timestamp = Annotated[AwareDatetime, AfterValidator(_storable_timestamp)]
# NaN и бесконечность база в jsonb не примет, поэтому они запрещены явно.
Latitude = Annotated[float, Field(ge=-90, le=90, allow_inf_nan=False)]
Longitude = Annotated[float, Field(ge=-180, le=180, allow_inf_nan=False)]


class TripStartData(BaseModel):
    """Точка старта в городе: отель или место на карте."""

    kind: Literal["hotel", "point"]
    name: Text | None = Field(default=None, max_length=300)
    lat: Latitude
    lon: Longitude
    hotel_id: Annotated[int, Field(ge=-MAX_BIGINT - 1, le=MAX_BIGINT)] | Text | None = None


class TripDestinationData(BaseModel):
    """Город поездки — снимок на момент выбора. Номера направления и отеля сервер не сверяет
    со справочниками: их обновление или удаление поездку не меняет."""

    destination_id: int | None = Field(default=None, ge=1, le=MAX_INTEGER)
    name: Text = Field(min_length=1, max_length=200)
    region: Text | None = None
    country_code: Text | None = None
    country: Text | None = None
    lat: Latitude
    lon: Longitude
    radius_km: float = Field(gt=0, le=50, allow_inf_nan=False)
    days: int = Field(ge=1, le=366)
    start: TripStartData | None = None


class TripData(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    title: Text = Field(min_length=1, max_length=200)
    description: Text | None = None
    start_date: date
    end_date: date
    cover_url: Text | None = Field(default=None, max_length=1000)
    # Города по порядку посещения. Поля нет в запросе — приложение о нём не знает,
    # и синхронизация оставляет сохранённые города; пустой список их убирает.
    destinations: list[TripDestinationData] = Field(default_factory=list, max_length=MAX_TRIP_DESTINATIONS)
    # Способ передвижения; null — не выбран. Поля нет в запросе — сохранённый выбор остаётся.
    travel_profile: Profile | None = None
    # Убрана в архив вручную, до окончания. Поля нет в запросе — сохранённая отметка остаётся.
    archived: bool = False
    updated_at: Timestamp
    deleted_at: Timestamp | None = None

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
    custom_title: Text | None = Field(default=None, max_length=300)
    custom_lat: float | None = Field(default=None, ge=-90, le=90)
    custom_lon: float | None = Field(default=None, ge=-180, le=180)
    day_index: int = Field(ge=0, le=365)
    position: int = Field(ge=0, le=MAX_INTEGER)
    start_time: time | None = None
    duration_min: int | None = Field(default=None, ge=0, le=1440)
    updated_at: Timestamp
    deleted_at: Timestamp | None = None


class TripNoteData(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    trip_id: uuid.UUID
    item_id: uuid.UUID | None = None
    text: Text = Field(default="", max_length=20000)
    photos: list[Text] = Field(default_factory=list, max_length=50)
    created_at: Timestamp
    updated_at: Timestamp
    deleted_at: Timestamp | None = None


@dataclass(frozen=True)
class InvalidRow:
    """Строка, содержимое которой не прошло проверку: известно только, какая она и когда
    изменена. `None` — отметки времени нет или она сама недопустима."""

    id: uuid.UUID
    updated_at: datetime | None
    deleted_at: datetime | None


_uuid_adapter = TypeAdapter(uuid.UUID)
_timestamp_adapter = TypeAdapter(Timestamp)


def _valid_or_none(adapter: TypeAdapter, value: Any) -> Any:
    try:
        return adapter.validate_python(value)
    except ValidationError:
        return None


def _keep_invalid(value: Any, handler: ValidatorFunctionWrapHandler) -> Any:
    """Недопустимая строка не отклоняет весь запрос, а доходит до синхронизации как `InvalidRow`.

    Без корректного id о строке нельзя даже ответить — это ошибка самого запроса."""
    try:
        return handler(value)
    except ValidationError:
        row_id = _valid_or_none(_uuid_adapter, value.get("id")) if isinstance(value, dict) else None
        if row_id is None:
            raise
        return InvalidRow(
            id=row_id,
            updated_at=_valid_or_none(_timestamp_adapter, value.get("updated_at")),
            deleted_at=_valid_or_none(_timestamp_adapter, value.get("deleted_at")),
        )


# В списках запроса вместо недопустимой строки лежит InvalidRow. В типе он не указан,
# чтобы описание API показывало только настоящие поля строк.
_OrInvalid = WrapValidator(_keep_invalid)


class SyncRequest(BaseModel):
    # Последний номер изменения, который клиент уже получил; 0 — первая синхронизация.
    cursor: int = Field(default=0, ge=0, le=MAX_BIGINT)
    trips: list[Annotated[TripData, _OrInvalid]] = Field(default_factory=list, max_length=MAX_SYNC_BATCH)
    items: list[Annotated[TripItemData, _OrInvalid]] = Field(default_factory=list, max_length=MAX_SYNC_BATCH)
    notes: list[Annotated[TripNoteData, _OrInvalid]] = Field(default_factory=list, max_length=MAX_SYNC_BATCH)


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
