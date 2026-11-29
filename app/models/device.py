import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Integer, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin


class Device(TimestampMixin, Base):
    """Устройство пользователя, на которое можно отправить push-уведомление."""

    __tablename__ = "devices"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # Токен выдаёт служба уведомлений платформы; он уникален для установки приложения.
    token: Mapped[str] = mapped_column(String(512), unique=True, nullable=False)
    platform: Mapped[str] = mapped_column(String(10), nullable=False)
    # Часовой пояс устройства (IANA, например Europe/Kaliningrad). Время пунктов расписания
    # хранится без пояса — «10:30 по местному», и перевести его в момент времени можно,
    # только зная, где находится устройство.
    timezone: Mapped[str] = mapped_column(String(64), nullable=False)
    # За сколько минут до начала пункта напоминать на этом устройстве; пусто — срок
    # по умолчанию из настроек сервера.
    reminder_lead_min: Mapped[int | None] = mapped_column(Integer)


class ReminderSent(Base):
    """Отметка об отправленном напоминании — чтобы не отправить его дважды.

    Момент события входит в ключ: если пункт перенесли на другое время, это уже новое
    событие, и о нём нужно напомнить снова."""

    __tablename__ = "reminders_sent"

    item_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("trip_items.id", ondelete="CASCADE"), primary_key=True
    )
    device_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("devices.id", ondelete="CASCADE"), primary_key=True
    )
    event_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    sent_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
