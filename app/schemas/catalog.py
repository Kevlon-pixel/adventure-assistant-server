import uuid
from datetime import datetime

from geoalchemy2.shape import to_shape
from pydantic import BaseModel, ConfigDict, Field

from app.models.catalog import Place


class GeoPoint(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)


class CategoryOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    slug: str
    name: str
    default_visit_min: int


class CategoryCreate(BaseModel):
    slug: str = Field(min_length=1, max_length=50, pattern=r"^[a-z0-9_]+$")
    name: str = Field(min_length=1, max_length=100)
    default_visit_min: int = Field(default=60, ge=5, le=1440)
    # Место в списке категорий; не задано — новая категория встаёт последней.
    sort_order: int | None = None


class CategoryUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    default_visit_min: int | None = Field(default=None, ge=5, le=1440)
    sort_order: int | None = None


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
            images=place.images,
            is_published=place.is_published,
            updated_at=place.updated_at,
            distance_m=round(distance_m, 1) if distance_m is not None else None,
        )


class PlacePage(BaseModel):
    items: list[PlaceOut]
    total: int


class PlaceCreate(BaseModel):
    name: str = Field(min_length=1, max_length=300)
    category: str
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)
    description: str | None = None
    address: str | None = Field(default=None, max_length=500)
    city: str | None = Field(default=None, max_length=200)
    opening_hours: str | None = Field(default=None, max_length=500)
    website: str | None = Field(default=None, max_length=1000)
    phone: str | None = Field(default=None, max_length=100)
    wikipedia_url: str | None = Field(default=None, max_length=1000)
    visit_duration_min: int | None = Field(default=None, ge=5, le=1440)
    popularity: float = Field(default=0.3, ge=0, le=1)
    image_url: str | None = Field(default=None, max_length=1000)
    images: list[str] = Field(default_factory=list, max_length=30)
    is_published: bool = True


class PlaceUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=300)
    category: str | None = None
    lat: float | None = Field(default=None, ge=-90, le=90)
    lon: float | None = Field(default=None, ge=-180, le=180)
    description: str | None = None
    address: str | None = Field(default=None, max_length=500)
    city: str | None = Field(default=None, max_length=200)
    opening_hours: str | None = Field(default=None, max_length=500)
    website: str | None = Field(default=None, max_length=1000)
    phone: str | None = Field(default=None, max_length=100)
    wikipedia_url: str | None = Field(default=None, max_length=1000)
    visit_duration_min: int | None = Field(default=None, ge=5, le=1440)
    popularity: float | None = Field(default=None, ge=0, le=1)
    image_url: str | None = Field(default=None, max_length=1000)
    images: list[str] | None = Field(default=None, max_length=30)
    is_published: bool | None = None
