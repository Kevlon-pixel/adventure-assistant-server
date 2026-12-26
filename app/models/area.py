import uuid
from datetime import datetime

from geoalchemy2 import Geography
from sqlalchemy import BigInteger, Boolean, DateTime, Float, ForeignKey, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class Area(Base):
    """Круг, места и отели которого собраны из открытых источников по запросу пользователя."""

    __tablename__ = "areas"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    # Что это за область: направление справочника либо точка с названием (`services/areas.py`).
    # Уникальность ключа не даёт завести одну область дважды.
    key: Mapped[str] = mapped_column(String(700), unique=True, nullable=False)
    # Направление может исчезнуть из справочника; уже загруженная область от этого не страдает.
    destination_id: Mapped[int | None] = mapped_column(ForeignKey("destinations.id", ondelete="SET NULL"))
    name: Mapped[str] = mapped_column(String(400), nullable=False)
    location = mapped_column(Geography(geometry_type="POINT", srid=4326, spatial_index=False), nullable=False)
    radius_km: Mapped[float] = mapped_column(Float, nullable=False)
    # Радиус уже увеличен: мест рядом мало, второй раз круг не растёт.
    is_expanded: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false", nullable=False)

    status: Mapped[str] = mapped_column(String(20), nullable=False)
    stage: Mapped[str | None] = mapped_column(String(20))
    error: Mapped[str | None] = mapped_column(String(30))
    places_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    hotels_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    # Когда места последний раз успешно загружены. Пока не пусто, область готова, даже если
    # прямо сейчас обновляется.
    loaded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    # Очередь: когда приступать к следующей попытке. Пусто — загружать нечего.
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    # Кто загружает и до какого времени он обещал отозваться. Просроченную загрузку
    # подхватывает другой процесс, а прежний свой результат записать уже не сможет.
    lease_token: Mapped[uuid.UUID | None] = mapped_column()
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (Index("ix_areas_next_attempt_at", "next_attempt_at"),)


class AreaPlace(Base):
    """Место найдено при загрузке области. Одно место бывает в нескольких областях сразу."""

    __tablename__ = "area_places"

    area_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("areas.id", ondelete="CASCADE"), primary_key=True)
    place_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("places.id", ondelete="CASCADE"), primary_key=True, index=True
    )


class Hotel(Base):
    """Отель из OpenStreetMap. Это не место каталога: в поиск, на карту и в подбор не попадает."""

    __tablename__ = "hotels"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(300), nullable=False)
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    location = mapped_column(Geography(geometry_type="POINT", srid=4326, spatial_index=False), nullable=False)
    address: Mapped[str | None] = mapped_column(String(500))
    stars: Mapped[int | None] = mapped_column(Integer)
    osm_type: Mapped[str] = mapped_column(String(10), nullable=False)
    osm_id: Mapped[int] = mapped_column(BigInteger, nullable=False)

    __table_args__ = (Index("uq_hotels_osm", "osm_type", "osm_id", unique=True),)


class AreaHotel(Base):
    __tablename__ = "area_hotels"

    area_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("areas.id", ondelete="CASCADE"), primary_key=True)
    hotel_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("hotels.id", ondelete="CASCADE"), primary_key=True, index=True
    )


class SourceSlot(Base):
    """Время, раньше которого к источнику обращаться нельзя, — общее для всех процессов."""

    __tablename__ = "source_slots"

    source: Mapped[str] = mapped_column(String(200), primary_key=True)
    next_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
