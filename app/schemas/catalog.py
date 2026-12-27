import uuid
from datetime import datetime
from typing import Any, NamedTuple

from geoalchemy2.shape import to_shape
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import ColumnElement, and_, case, false, func, not_, or_, true

from app.core.types import CategoryGroup
from app.models.catalog import Category, Place
from app.schemas.text import Text

# Больше в целочисленный столбец базы не помещается.
MAX_SORT_ORDER = 2**31 - 1

_CITY_SIGHTS = ("monument", "architecture", "sight")


class _Kind(NamedTuple):
    """Вид места, который узнаётся по словам. Регистр не важен."""

    # Одно из слов есть в названии...
    name: tuple[str, ...]
    # ...или в начале описания, где сказано, что это такое.
    opening: tuple[str, ...] = ()
    # И ни одного из этих — в названии и во всём описании.
    not_name: tuple[str, ...] = ()
    not_description: tuple[str, ...] = ()


# Знаменитые соборы и корабли записаны в музеи, но времени на них нужно меньше.
_CHURCH = _Kind(
    name=("собор", "храм", "церковь", "мечеть", "монастырь"),
    opening=("православный храм", "католический храм", "буддийский храм"),
    not_name=("музе", "museum"),
)
_SHIP_WORDS = ("корабль", "крейсер", "ледокол", "подводная лодка", "судно")
_SHIP = _Kind(name=_SHIP_WORDS, opening=_SHIP_WORDS, not_name=("музе", "museum"))
_KREMLIN = _Kind(name=("кремль",))
# Крепостную башню осматривают снаружи, как памятник. По названию «Троицкую» от «Останкинской» не
# отличить, а описание крепостной называет кремль или крепость.
_TOWER = _Kind(name=("башня", "tower", "skytree"), not_description=("кремл", "крепост"))
_OPENING_LENGTH = 150
# Знак ударения: в описаниях из Википедии он стоит внутри слов.
_STRESS = "\u0301"
# Сколько минут занимает место: (категории, известность от, вид, минуты).
# Действует первое подходящее правило, остальным местам время даёт категория.
_VISIT_MIN = (
    (("museum",), 0, _CHURCH, 60),
    (("museum",), 0, _SHIP, 90),
    (("museum",), 0.85, None, 180),
    (("museum",), 0.79, None, 120),
    (("religion",), 0.85, None, 60),
    (("park",), 0.79, None, 120),
    (("castle", *_CITY_SIGHTS), 0.79, _KREMLIN, 120),
    (_CITY_SIGHTS, 0.9, _TOWER, 120),
    (_CITY_SIGHTS, 0.79, _TOWER, 90),
    (_CITY_SIGHTS, 0.79, None, 45),
)


def visit_minutes(place: Place) -> int:
    """Время на посещение: своё у места, иначе по виду и известности, иначе типовое для категории.
    То же для запросов считает `visit_minutes_sql`."""
    if place.visit_duration_min is not None:
        return place.visit_duration_min
    for categories, popularity, kind, minutes in _VISIT_MIN:
        known = place.category.slug in categories and place.popularity >= popularity
        if known and (kind is None or _is_kind(place, kind)):
            return minutes
    return place.category.default_visit_min


def _is_kind(place: Place, kind: _Kind) -> bool:
    def has(text: str, words: tuple[str, ...]) -> bool:
        return any(word in text.lower() for word in words)

    description = (place.description or "").replace(_STRESS, "")
    return (
        (has(place.name, kind.name) or has(description[:_OPENING_LENGTH], kind.opening))
        and not has(place.name, kind.not_name)
        and not has(description, kind.not_description)
    )


def visit_minutes_sql() -> ColumnElement[int]:
    """`visit_minutes` для запроса, в котором есть и Place, и Category."""
    rules = [
        (
            and_(
                Category.slug.in_(categories),
                Place.popularity >= popularity,
                true() if kind is None else _is_kind_sql(kind),
            ),
            minutes,
        )
        for categories, popularity, kind, minutes in _VISIT_MIN
    ]
    return func.coalesce(Place.visit_duration_min, case(*rules, else_=Category.default_visit_min))


def _is_kind_sql(kind: _Kind) -> ColumnElement[bool]:
    def has(text: ColumnElement[str], words: tuple[str, ...]) -> ColumnElement[bool]:
        return or_(false(), *(text.icontains(word) for word in words))

    description = func.replace(func.coalesce(Place.description, ""), _STRESS, "")
    return and_(
        or_(has(Place.name, kind.name), has(func.left(description, _OPENING_LENGTH), kind.opening)),
        not_(has(Place.name, kind.not_name)),
        not_(has(description, kind.not_description)),
    )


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
    # Оценка времени на посещение: своя у места либо посчитанная, см. `visit_minutes`.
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
            visit_duration_min=visit_minutes(place),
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
