"""Приводит каталог мест в базе в соответствие с JSON-файлом.

Файл — источник правды для мест, пришедших из открытых данных:

- место, которого в базе нет, добавляется;
- место, которое в базе есть, обновляется;
- место, которого больше нет в файле, удаляется; если оно стоит в чьей-то поездке —
  снимается с публикации, чтобы поездка его не потеряла.

Места, которые добавил или правил модератор, не затрагиваются: правка модератора важнее
свежих данных из источника.

Запуск:  uv run python -m scripts.seed_places [путь к файлу]
"""

import asyncio
import json
import sys
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.cache import close_cache, invalidate_catalog
from app.core.db import dispose_engine, get_sessionmaker
from app.models import Category, Place, TripItem

DEFAULT_FILE = Path(__file__).resolve().parent.parent / "data" / "places_kaliningrad.json"

# Происхождение мест, которыми распоряжается импорт.
IMPORTED_SOURCES = ("osm", "wikidata")


@dataclass
class SeedReport:
    added: int = 0
    updated: int = 0
    # Правил модератор — импорт пропустил.
    kept: int = 0
    removed: int = 0
    # Стоит в поездке — снято с публикации вместо удаления.
    hidden: int = 0
    total: int = 0


def _fields(record: dict, category_id: int) -> dict:
    """Поля места, которые задаёт источник."""
    return {
        "name": record["name"][:300],
        "description": record["description"],
        "category_id": category_id,
        "location": f"SRID=4326;POINT({record['lon']} {record['lat']})",
        "address": record["address"],
        "city": record["city"],
        "opening_hours": (record["opening_hours"] or "")[:500] or None,
        "website": (record["website"] or "")[:1000] or None,
        "phone": (record["phone"] or "")[:100] or None,
        "wikipedia_url": record["wikipedia_url"],
        "wikidata_id": record["wikidata_id"],
        "image_url": record["image_url"],
        "popularity": record["popularity"],
    }


async def sync_places(session: AsyncSession, records: list[dict]) -> SeedReport:
    categories = {c.slug: c.id for c in await session.scalars(select(Category))}
    unknown = sorted({r["category"] for r in records} - categories.keys())
    if unknown:
        raise SystemExit(f"В базе нет категорий: {', '.join(unknown)}. Сначала выполните миграции.")

    # Место из выгрузки OSM опознаётся по её идентификатору, место из Wikidata — по своему.
    places = list(await session.scalars(select(Place)))
    by_osm = {(p.osm_type, p.osm_id): p for p in places if p.osm_id is not None}
    by_wikidata = {p.wikidata_id: p for p in places if p.osm_id is None and p.wikidata_id}

    report = SeedReport()
    matched: set = set()
    for record in records:
        source = record.get("source", "osm")
        if source == "osm":
            place = by_osm.get((record["osm_type"], record["osm_id"]))
        else:
            place = by_wikidata.get(record["wikidata_id"])
        fields = _fields(record, categories[record["category"]])
        if place is None:
            session.add(Place(**fields, source=source, osm_type=record["osm_type"], osm_id=record["osm_id"]))
            report.added += 1
            continue
        matched.add(place.id)
        if place.source not in IMPORTED_SOURCES:
            report.kept += 1
            continue
        for field, value in fields.items():
            setattr(place, field, value)
        # Место могло быть снято с публикации прошлым импортом, пока его не было в файле.
        place.is_published = True
        report.updated += 1

    stale = [p for p in places if p.source in IMPORTED_SOURCES and p.id not in matched]
    if stale:
        in_trips = set(
            await session.scalars(
                select(TripItem.place_id).where(TripItem.place_id.in_([p.id for p in stale])).distinct()
            )
        )
        for place in stale:
            if place.id in in_trips:
                place.is_published = False
                report.hidden += 1
            else:
                await session.delete(place)
                report.removed += 1

    await session.commit()
    report.total = await session.scalar(select(func.count()).select_from(Place)) or 0
    return report


async def seed(path: Path) -> SeedReport:
    records = json.loads(path.read_text(encoding="utf-8"))
    async with get_sessionmaker()() as session:
        report = await sync_places(session, records)
    # Кэш каталога после массовой загрузки устарел.
    await invalidate_catalog()
    return report


async def main() -> None:
    path = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_FILE
    try:
        report = await seed(path)
    finally:
        await close_cache()
        await dispose_engine()
    print(
        f"Загружено из {path.name}: добавлено {report.added}, обновлено {report.updated}, "
        f"оставлено как у модератора {report.kept}, удалено {report.removed}, "
        f"снято с публикации {report.hidden}. Всего мест в каталоге: {report.total}"
    )


if __name__ == "__main__":
    asyncio.run(main())
