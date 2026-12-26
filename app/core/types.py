"""Перечисления предметной области, общие для схем API и сервисов."""

from enum import StrEnum


class Profile(StrEnum):
    """Способ передвижения."""

    foot = "foot"
    car = "car"


class Pace(StrEnum):
    """Темп поездки: сколько активного времени закладывается в день."""

    relaxed = "relaxed"
    normal = "normal"
    intense = "intense"


class CategoryGroup(StrEnum):
    """Группа категорий: по ней приложение раскладывает длинный список на части."""

    city = "city"
    culture = "culture"
    nature = "nature"
    other = "other"


class AreaStatus(StrEnum):
    """Состояние области загрузки мест для приложения."""

    pending = "pending"
    loading = "loading"
    ready = "ready"
    failed = "failed"


class AreaStage(StrEnum):
    """Чем занята загрузка области."""

    places = "places"
    details = "details"
    saving = "saving"


class SourceFailure(StrEnum):
    """Почему открытый источник не дал данных."""

    source_unavailable = "source_unavailable"
    rate_limited = "rate_limited"
    timeout = "timeout"


class HotelKind(StrEnum):
    """Вид размещения — значение тега tourism в OpenStreetMap."""

    hotel = "hotel"
    hostel = "hostel"
    guest_house = "guest_house"
    apartment = "apartment"
    motel = "motel"


# Самый большой срок напоминания, какой можно выбрать на устройстве, — сутки до начала.
MAX_REMINDER_LEAD_MIN = 24 * 60
