import uuid
from datetime import date, datetime, time

from geoalchemy2 import Geography
from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    Time,
    false,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, SyncMixin


class Trip(SyncMixin, Base):
    __tablename__ = "trips"

    owner_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    start_date: Mapped[date] = mapped_column(Date, nullable=False)
    end_date: Mapped[date] = mapped_column(Date, nullable=False)
    cover_url: Mapped[str | None] = mapped_column(String(1000))
    # Города поездки по порядку (`TripDestinationData`). Список целиком меняется вместе с поездкой
    # и хранит снимки, а не ссылки на справочники, поэтому отдельной таблицы у него нет.
    destinations: Mapped[list[dict]] = mapped_column(JSONB, default=list, server_default="[]", nullable=False)
    # Способ передвижения (`Profile`); NULL — не выбран.
    travel_profile: Mapped[str | None] = mapped_column(String(10))
    # Убрана в архив вручную, до окончания. Архив по датам вычисляет приложение.
    archived: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)


class TripItem(SyncMixin, Base):
    """Пункт расписания поездки: место из каталога либо произвольная точка."""

    __tablename__ = "trip_items"

    trip_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("trips.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # По индексу импорт и удаление места узнают, стоит ли оно в поездках.
    place_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("places.id", ondelete="SET NULL"), index=True
    )
    # Для точек не из каталога название и координаты задаёт пользователь.
    custom_title: Mapped[str | None] = mapped_column(String(300))
    custom_lat: Mapped[float | None] = mapped_column(Float)
    custom_lon: Mapped[float | None] = mapped_column(Float)
    # Номер дня от начала поездки (0 — первый день): при сдвиге дат план едет вместе с ними.
    day_index: Mapped[int] = mapped_column(Integer, nullable=False)
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    start_time: Mapped[time | None] = mapped_column(Time)
    duration_min: Mapped[int | None] = mapped_column(Integer)


class TripNote(SyncMixin, Base):
    """Личная заметка к поездке или к конкретному пункту, с фотографиями."""

    __tablename__ = "trip_notes"

    trip_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("trips.id", ondelete="CASCADE"), nullable=False, index=True
    )
    item_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("trip_items.id", ondelete="SET NULL"))
    text: Mapped[str] = mapped_column(Text, default="", server_default="", nullable=False)
    photos: Mapped[list[str]] = mapped_column(JSONB, default=list, server_default="[]", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class Route(Base):
    """Построенный маршрут. Ключ — хэш профиля и точек, поэтому повторный запрос
    того же маршрута берётся из базы, а не считается заново."""

    __tablename__ = "routes"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    profile: Mapped[str] = mapped_column(String(10), nullable=False)
    waypoints_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    distance_m: Mapped[float] = mapped_column(Float, nullable=False)
    duration_s: Mapped[float] = mapped_column(Float, nullable=False)
    geometry = mapped_column(
        Geography(geometry_type="LINESTRING", srid=4326, spatial_index=False), nullable=False
    )
    legs: Mapped[list[dict]] = mapped_column(JSONB, nullable=False)
    # Кто построил: own — свой OSRM, external — внешний сервер.
    source: Mapped[str] = mapped_column(String(20), nullable=False)
    # Версия карты своего OSRM; пустая строка — граф собран без пометки. У внешнего сервера её нет.
    map_version: Mapped[str | None] = mapped_column(String)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    # После этого срока маршрут строится заново; прежний остаётся на случай неудачи.
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    __table_args__ = (Index("uq_routes_profile_hash", "profile", "waypoints_hash", unique=True),)
