import uuid
from datetime import datetime
from typing import Any

from geoalchemy2.shape import to_shape
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.core.types import CategoryGroup
from app.models.catalog import Place
from app.schemas.text import Text

# Больше в целочисленный столбец базы не помещается.
MAX_SORT_ORDER = 2**31 - 1


def _not_null(value: Any) -> Any:
    """Не даёт очистить обязательное поле. Значение по умолчанию у непришедшего поля не проверяется."""
    if value is None:
        raise ValueError("must not be null")
    return value


class GeoPoint(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)


class CategoryOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    slug: str
    name: str
    default_visit_min: int
    group: CategoryGroup


class CategoryCreate(BaseModel):
    slug: str = Field(min_length=1, max_length=50, pattern=r"^[a-z0-9_]+$")
    name: Text = Field(min_length=1, max_length=100)
    default_visit_min: int = Field(default=60, ge=5, le=1440)
    group: CategoryGroup = CategoryGroup.other
    # Место в списке категорий; не задано — новая категория встаёт последней.
    sort_order: int | None = Field(default=None, ge=-MAX_SORT_ORDER, le=MAX_SORT_ORDER)


class CategoryUpdate(BaseModel):
    """Правка категории: меняются только присланные поля. Очистить поле нельзя — все обязательные."""

    name: Text | None = Field(default=None, min_length=1, max_length=100)
    default_visit_min: int | None = Field(default=None, ge=5, le=1440)
    group: CategoryGroup | None = None
    sort_order: int | None = Field(default=None, ge=-MAX_SORT_ORDER, le=MAX_SORT_ORDER)

    _required = field_validator("*")(_not_null)


class CityOut(BaseModel):
    name: str
    # Центр — середина между местами каталога в этом городе, то есть его туристическая часть.
    lat: float
    lon: float
    places_count: int


class PlaceOut(BaseModel):
    id: uuid.UUID
    name: str
    description: str | None
    category: str
    lat: float
    lon: float
    address: str | None
    city: str | None
    opening_hours: str | None
    website: str | None
    phone: str | None
    wikipedia_url: str | None
    # Оценка времени на посещение: своя у места либо типовая для категории.
    visit_duration_min: int
    popularity: float
    image_url: str | None
    images: list[str]
    is_published: bool
    updated_at: datetime
    # Заполняется только когда в запросе была точка отсчёта.
    distance_m: float | None = None

    @classmethod
    def from_model(cls, place: Place, distance_m: float | None = None) -> "PlaceOut":
        point = to_shape(place.location)
        return cls(
            id=place.id,
            name=place.name,
            description=place.description,
            category=place.category.slug,
            lat=point.y,
            lon=point.x,
            address=place.address,
            city=place.city,
            opening_hours=place.opening_hours,
            website=place.website,
            phone=place.phone,
            wikipedia_url=place.wikipedia_url,
            visit_duration_min=place.visit_duration_min or place.category.default_visit_min,
            popularity=place.popularity,
            image_url=place.image_url,
            # До проверки правок вместо списка мог сохраниться null.
            images=place.images or [],
            is_published=place.is_published,
            updated_at=place.updated_at,
            distance_m=round(distance_m, 1) if distance_m is not None else None,
        )


class PlacePage(BaseModel):
    items: list[PlaceOut]
    total: int


class PlaceDetails(BaseModel):
    """Необязательные сведения о месте — общие для создания и правки."""

    description: Text | None = None
    address: Text | None = Field(default=None, max_length=500)
    city: Text | None = Field(default=None, max_length=200)
    opening_hours: Text | None = Field(default=None, max_length=500)
    website: Text | None = Field(default=None, max_length=1000)
    phone: Text | None = Field(default=None, max_length=100)
    wikipedia_url: Text | None = Field(default=None, max_length=1000)
    visit_duration_min: int | None = Field(default=None, ge=5, le=1440)
    image_url: Text | None = Field(default=None, max_length=1000)


class PlaceCreate(PlaceDetails):
    name: Text = Field(min_length=1, max_length=300)
    category: Text
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)
    popularity: float = Field(default=0.3, ge=0, le=1)
    images: list[Text] = Field(default_factory=list, max_length=30)
    is_published: bool = True


class PlaceUpdate(PlaceDetails):
    """Правка места: меняются только присланные поля, явный null очищает поле. Обязательное
    поле очистить нельзя."""

    name: Text | None = Field(default=None, min_length=1, max_length=300)
    category: Text | None = None
    lat: float | None = Field(default=None, ge=-90, le=90)
    lon: float | None = Field(default=None, ge=-180, le=180)
    popularity: float | None = Field(default=None, ge=0, le=1)
    images: list[Text] | None = Field(default=None, max_length=30)
    is_published: bool | None = None

    _required = field_validator("name", "category", "lat", "lon", "popularity", "is_published")(_not_null)

    @field_validator("images")
    @classmethod
    def no_images(cls, value: list[str] | None) -> list[str]:
        # Очищенная галерея — пустой список: null в этом поле хранить нельзя.
        return value or []
