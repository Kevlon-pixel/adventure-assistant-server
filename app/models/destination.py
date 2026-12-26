from geoalchemy2 import Geography
from sqlalchemy import Boolean, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class Destination(Base):
    """Населённый пункт, который можно выбрать целью поездки. Источник — GeoNames;
    таблицу целиком наполняет scripts/load_destinations.py."""

    __tablename__ = "destinations"

    # Идентификатор GeoNames: постоянный, поэтому повторная загрузка обновляет те же строки.
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    name_ru: Mapped[str | None] = mapped_column(String(400))
    # Регион и страна — по-русски, если перевод есть, иначе как в GeoNames.
    region: Mapped[str | None] = mapped_column(String(400))
    country_code: Mapped[str | None] = mapped_column(String(2))
    country: Mapped[str | None] = mapped_column(String(400))
    # Индекс GIST создаётся явно ниже, поэтому автоиндекс GeoAlchemy отключён.
    location = mapped_column(Geography(geometry_type="POINT", srid=4326, spatial_index=False), nullable=False)
    population: Mapped[int | None] = mapped_column(Integer)
    # Вид населённого пункта — код GeoNames: PPLC — столица, PPLA — центр региона, PPL — прочие.
    feature_code: Mapped[str] = mapped_column(String(10), nullable=False)

    __table_args__ = (Index("ix_destinations_location", "location", postgresql_using="gist"),)


class DestinationName(Base):
    """Все известные названия населённых пунктов: на разных языках, прежние, разговорные.
    Нужны, чтобы узнать «München», «東京都» или «Алма-Ату»; пользователю показывается `Destination`.

    Внешнего ключа нет намеренно: строк почти миллион, и загрузка справочника каждый раз
    переписывает таблицу целиком."""

    __tablename__ = "destination_names"

    # Название, приведённое к виду для поиска (`services/destinations.py: search_key`).
    # Порядок "C" — побайтовый: с ним первичный ключ находит строки по началу названия.
    key: Mapped[str] = mapped_column(String(400, collation="C"), primary_key=True)
    destination_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    # Основное, латинское или русское: по таким подсказки ищутся в первую очередь.
    is_main: Mapped[bool] = mapped_column(Boolean, nullable=False)
