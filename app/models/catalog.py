import uuid
from datetime import datetime

from geoalchemy2 import Geography
from sqlalchemy import BigInteger, Boolean, DateTime, Float, ForeignKey, Index, Integer, String, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TimestampMixin


class Category(Base):
    __tablename__ = "categories"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    slug: Mapped[str] = mapped_column(String(50), unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    # Сколько минут в среднем занимает посещение — запасное значение для мест без своей оценки.
    default_visit_min: Mapped[int] = mapped_column(Integer, default=60, server_default="60", nullable=False)
    sort_order: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    # Группа, в которой категорию показывает приложение: город, культура, природа, прочее.
    # Столбец назван иначе, чем поле: «group» в SQL — служебное слово.
    group: Mapped[str] = mapped_column(
        "group_slug", String(20), default="other", server_default="other", nullable=False
    )


class Place(TimestampMixin, Base):
    __tablename__ = "places"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(300), nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    category_id: Mapped[int] = mapped_column(ForeignKey("categories.id", ondelete="RESTRICT"), nullable=False)
    # Индекс GIST создаётся явно ниже, поэтому автоиндекс GeoAlchemy отключён.
    location = mapped_column(Geography(geometry_type="POINT", srid=4326, spatial_index=False), nullable=False)
    address: Mapped[str | None] = mapped_column(String(500))
    city: Mapped[str | None] = mapped_column(String(200))
    opening_hours: Mapped[str | None] = mapped_column(String(500))
    website: Mapped[str | None] = mapped_column(String(1000))
    phone: Mapped[str | None] = mapped_column(String(100))
    wikipedia_url: Mapped[str | None] = mapped_column(String(1000))
    visit_duration_min: Mapped[int | None] = mapped_column(Integer)
    # Известность места от 0 до 1; считается при импорте, участвует в ранжировании.
    popularity: Mapped[float] = mapped_column(Float, default=0.0, server_default="0", nullable=False)
    image_url: Mapped[str | None] = mapped_column(String(1000))
    images: Mapped[list[str]] = mapped_column(JSONB, default=list, server_default="[]", nullable=False)
    is_published: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true", nullable=False)
    # Модератор убрал место: в каталоге его нет ни для кого. Запись остаётся ради поездок, где оно
    # стоит, и чтобы импорт не добавил его заново.
    removed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Происхождение записи: 'osm' и 'wikidata' — импорт из открытых данных,
    # 'manual' — место добавил или правил модератор, и импорт его не трогает.
    source: Mapped[str] = mapped_column(String(20), default="manual", server_default="manual", nullable=False)
    # Место стоит в файле каталога региона: его сведения и удаление — дело scripts/seed_places.py.
    # У мест, загруженных по запросу, отметки нет, и файл ими не распоряжается.
    from_file: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false", nullable=False)
    osm_type: Mapped[str | None] = mapped_column(String(10))
    osm_id: Mapped[int | None] = mapped_column(BigInteger)
    wikidata_id: Mapped[str | None] = mapped_column(String(20))
    created_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))

    category: Mapped[Category] = relationship(lazy="joined")

    __table_args__ = (
        Index("ix_places_location", "location", postgresql_using="gist"),
        Index(
            "ix_places_name_trgm",
            "name",
            postgresql_using="gin",
            postgresql_ops={"name": "gin_trgm_ops"},
        ),
        Index("ix_places_category", "category_id"),
        Index("uq_places_osm", "osm_type", "osm_id", unique=True),
        Index("ix_places_wikidata", "wikidata_id"),
    )
