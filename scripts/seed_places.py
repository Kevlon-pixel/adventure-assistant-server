"""Загружает каталог мест из JSON-файла в базу.

Повторный запуск безопасен: места из OSM сопоставляются по (osm_type, osm_id)
и обновляются, а добавленные вручную модераторами записи не затрагиваются.

Запуск:  uv run python -m scripts.seed_places [путь к файлу]
"""

import asyncio
import json
import sys
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert

from app.core.cache import close_cache, invalidate_catalog
from app.core.db import dispose_engine, get_sessionmaker
from app.models import Category, Place

DEFAULT_FILE = Path(__file__).resolve().parent.parent / "data" / "places_kaliningrad.json"
BATCH_SIZE = 500

# Поля, которые при повторном импорте перезаписываются свежими данными из источника.
UPDATED_FIELDS = (
    "name",
    "description",
    "category_id",
    "location",
    "address",
    "city",
    "opening_hours",
    "website",
    "phone",
    "wikipedia_url",
    "wikidata_id",
    "image_url",
    "popularity",
)


async def seed(path: Path) -> int:
    records = json.loads(path.read_text(encoding="utf-8"))
    async with get_sessionmaker()() as session:
        categories = {c.slug: c.id for c in await session.scalars(select(Category))}
        unknown = sorted({r["category"] for r in records} - categories.keys())
        if unknown:
            raise SystemExit(f"В базе нет категорий: {', '.join(unknown)}. Сначала выполните миграции.")

        rows = [
            {
                "osm_type": r["osm_type"],
                "osm_id": r["osm_id"],
                "name": r["name"][:300],
                "description": r["description"],
                "category_id": categories[r["category"]],
                "location": f"SRID=4326;POINT({r['lon']} {r['lat']})",
                "address": r["address"],
                "city": r["city"],
                "opening_hours": (r["opening_hours"] or "")[:500] or None,
                "website": (r["website"] or "")[:1000] or None,
                "phone": (r["phone"] or "")[:100] or None,
                "wikipedia_url": r["wikipedia_url"],
                "wikidata_id": r["wikidata_id"],
                "image_url": r["image_url"],
                "popularity": r["popularity"],
                "source": "osm",
            }
            for r in records
        ]
        for start in range(0, len(rows), BATCH_SIZE):
            statement = insert(Place).values(rows[start : start + BATCH_SIZE])
            statement = statement.on_conflict_do_update(
                index_elements=["osm_type", "osm_id"],
                set_={field: statement.excluded[field] for field in UPDATED_FIELDS}
                | {"updated_at": func.now()},
            )
            await session.execute(statement)
        await session.commit()
        total = await session.scalar(select(func.count()).select_from(Place))
    # Кэш каталога после массовой загрузки устарел.
    await invalidate_catalog()
    return total or 0


async def main() -> None:
    path = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_FILE
    try:
        total = await seed(path)
    finally:
        await close_cache()
        await dispose_engine()
    print(f"Загружено из {path.name}. Всего мест в каталоге: {total}")


if __name__ == "__main__":
    asyncio.run(main())
