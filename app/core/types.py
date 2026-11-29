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
