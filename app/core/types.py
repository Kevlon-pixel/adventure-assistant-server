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


# Самый большой срок напоминания, какой можно выбрать на устройстве, — сутки до начала.
MAX_REMINDER_LEAD_MIN = 24 * 60
