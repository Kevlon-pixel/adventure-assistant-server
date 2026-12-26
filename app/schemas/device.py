from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, Field, field_validator

from app.core.types import MAX_REMINDER_LEAD_MIN
from app.schemas.text import Text


class DeviceIn(BaseModel):
    token: Text = Field(min_length=1, max_length=512)
    platform: Literal["android", "ios"]
    # Название пояса по базе IANA, например Europe/Kaliningrad.
    timezone: str = Field(min_length=1, max_length=64)
    # За сколько минут до начала пункта напоминать; не задано — срок по умолчанию.
    reminder_lead_min: int | None = Field(default=None, ge=5, le=MAX_REMINDER_LEAD_MIN)

    @field_validator("timezone")
    @classmethod
    def known_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError("unknown time zone") from None
        return value
