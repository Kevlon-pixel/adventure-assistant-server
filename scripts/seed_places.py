"""Приводит каталог мест в базе в соответствие с JSON-файлом.

Файл — источник правды для мест, пришедших из открытых данных:

- место, которого в базе нет, добавляется;
- место, которое в базе есть, обновляется;
- место, которого больше нет в файле, удаляется; если оно стоит в чьей-то поездке —
  снимается с публикации, чтобы поездка его не потеряла.

Места, которые добавил или правил модератор, не затрагиваются: правка модератора важнее
свежих данных из источника. Не затрагиваются и места других городов, загруженные по запросу.

Запуск:  uv run python -m scripts.seed_places [путь к файлу]
"""

import asyncio
import json
import sys
from pathlib import Path

from app.core.cache import close_cache, invalidate_catalog
from app.core.db import dispose_engine, get_sessionmaker
from app.services.catalog_import import ImportReport, sync_places

DEFAULT_FILE = Path(__file__).resolve().parent.parent / "data" / "places_kaliningrad.json"


async def seed(path: Path) -> ImportReport:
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
    except LookupError as exc:
        raise SystemExit(f"В базе нет нужных категорий. Сначала выполните миграции. ({exc})") from None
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
