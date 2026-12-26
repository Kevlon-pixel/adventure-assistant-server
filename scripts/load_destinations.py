"""Загружает в базу справочник населённых пунктов мира из GeoNames.

Источник — https://download.geonames.org/export/dump/, лицензия CC BY 4.0: приложение,
которое показывает эти данные, обязано указать GeoNames.

- cities500 — пункты с населением от 500 человек и центры административных единиц;
- alternateNamesV2 — названия на разных языках, отсюда берутся русские;
- admin1CodesASCII и countryInfo — регионы и страны.

Файл — источник правды: новые пункты добавляются, прежние обновляются, исчезнувшие
удаляются. Всё в одной транзакции: сбой посреди загрузки оставляет базу прежней.
Скачанные файлы лежат в geonames-data/ и неделю используются повторно.

Запуск:  uv run python -m scripts.load_destinations [--refresh]
"""

import argparse
import asyncio
import re
import time
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass
from itertools import batched
from pathlib import Path

import httpx
from sqlalchemy import delete, func, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.cache import close_cache, invalidate_catalog
from app.core.db import dispose_engine, get_sessionmaker
from app.models import Destination, DestinationName
from app.services.destinations import search_key

BASE_URL = "https://download.geonames.org/export/dump/"
DATA_DIR = Path(__file__).resolve().parent.parent / "geonames-data"
CITIES, NAMES, REGIONS, COUNTRIES = (
    "cities500.zip",
    "alternateNamesV2.zip",
    "admin1CodesASCII.txt",
    "countryInfo.txt",
)
MAX_AGE_S = 7 * 24 * 3600
BATCH = 5000

# Не самостоятельные или уже не существующие пункты: район города, заброшенный,
# исторический, разрушенный, бывшая столица.
SKIPPED_CODES = {"PPLX", "PPLQ", "PPLH", "PPLW", "PPLCH"}

# В файле названий под видом языка записаны и ссылки, почтовые индексы, коды и транскрипции.
NOT_NAMES = {
    *("link", "wkdt", "post", "iata", "icao", "faac", "tcid"),
    *("unlc", "lauc", "nuts", "abbr", "phon"),
}
# Под пометкой ru встречаются транслит, украинские буквы и слова с латинской «O».
RUSSIAN_NAME = re.compile(r"(?=.*[А-Яа-яЁё])[А-Яа-яЁё0-9 .,'’()«»–—-]+")
LATIN_YO = re.compile(r"ë|yo", re.IGNORECASE)
ABBREVIATED = re.compile(r"\bо-в")
# Родовое слово после прилагательного: «Калининградская Область», «Ханты-Мансийский Автономный Округ».
# «Республика» сюда не входит: «Чеченская Республика» по норме пишется с заглавной.
REGION_KIND = re.compile(r"(?<=[йяе] )(?:Автономн(?:ый|ая) )?(?:Область|Край|Район|Округ|Регион|Острова)\b")
# Из нескольких равноправных названий для стран бывшего СССР вернее самое раннее: позже туда
# вносили старые имена без пометки (Серов — «Кабаковск»). Для остальных вернее самое позднее:
# первые внесены автоматически и с ошибками (Дехрадун — «Дехрадуне»).
EARLIEST_NAME_COUNTRIES = {
    *("RU", "BY", "UA", "MD", "LT", "LV", "EE"),
    *("GE", "AM", "AZ", "KZ", "UZ", "KG", "TJ", "TM"),
}
# Прежнее имя страны в GeoNames отмечено как основное и без признака «историческое»:
# общим правилом «Заир» не отличить.
COUNTRY_NAMES = {"CD": "Демократическая Республика Конго"}
# Регионы, у которых страна не указывается: Крым и Севастополь.
REGIONS_WITHOUT_COUNTRY = {"UA.11", "UA.20"}


@dataclass(frozen=True)
class RussianName:
    text: str
    # Порядковый номер записи в GeoNames.
    number: int
    preferred: bool
    short: bool


@dataclass
class LoadReport:
    added: int = 0
    updated: int = 0
    removed: int = 0


# --- Скачивание ---


def download(folder: Path, refresh: bool) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    for name in (CITIES, REGIONS, COUNTRIES, NAMES):
        path = folder / name
        if not refresh and path.exists() and time.time() - path.stat().st_mtime < MAX_AGE_S:
            print(f"{name}: используется скачанный ранее")
            continue
        # Недокачанный файл не должен подменить целый.
        part = path.with_name(name + ".part")
        with httpx.stream("GET", BASE_URL + name, timeout=60) as response, part.open("wb") as file:
            response.raise_for_status()
            total = int(response.headers.get("Content-Length", 0))
            shown = 0
            for chunk in response.iter_bytes(1 << 20):
                file.write(chunk)
                percent = file.tell() * 100 // total if total else 0
                if percent >= shown + 10:
                    shown = percent
                    print(f"{name}: {percent}% из {total / 1e6:.1f} МБ", flush=True)
        part.replace(path)


# --- Разбор ---


def _zip_lines(path: Path) -> Iterator[bytes]:
    with zipfile.ZipFile(path) as archive, archive.open(path.stem + ".txt") as file:
        yield from file


def read_names(
    path: Path, wanted: set[int]
) -> tuple[dict[int, list[RussianName]], dict[int, dict[str, bool]]]:
    """Названия нужных объектов: действующие русские — для показа и ключи всех — для поиска.
    Значение ключа — русское ли название."""
    russian: dict[int, list[RussianName]] = {}
    keys: dict[int, dict[str, bool]] = {}
    wanted_raw = {str(geoname_id).encode() for geoname_id in wanted}
    for line in _zip_lines(path):
        # Строк почти двадцать миллионов, поэтому целиком разбираются только нужные.
        if line.split(b"\t", 2)[1] not in wanted_raw:
            continue
        number, owner, language, name, preferred, short, colloquial, historic, _, until = (
            line.decode().rstrip("\r\n").split("\t")
        )
        # Из разговорных нужны только русские («Питер»): прочие — прозвища вроде «New York Van Java».
        if language in NOT_NAMES or (colloquial and language != "ru"):
            continue
        owner_keys, key = keys.setdefault(int(owner), {}), search_key(name)
        if key:
            owner_keys[key] = owner_keys.get(key, False) or language == "ru"
        if language == "ru" and not (colloquial or historic or until) and RUSSIAN_NAME.fullmatch(name):
            russian.setdefault(int(owner), []).append(
                RussianName(name.strip(), int(number), preferred == "1", short == "1")
            )
    return russian, keys


def pick_name(names: list[RussianName], earliest: bool = True, latin: str = "") -> str | None:
    """Лучшее из русских названий: полное, без сокращения «о-в», отмеченное как основное.
    То же название через «ё» берётся, если «ё» подтверждает основное название GeoNames `latin`:
    «Плёс» — Plyos, а «Почеп» — Pochep, хотя «Почёп» среди его названий тоже есть."""
    if not names:
        return None
    best = max(
        names,
        key=lambda n: (
            not ABBREVIATED.search(n.text),
            n.preferred,
            not n.short,
            -n.number if earliest else n.number,
        ),
    )
    if not LATIN_YO.search(latin):
        return best.text
    with_yo = (n.text for n in names if n.text != best.text and _without_yo(n.text) == best.text)
    return next(with_yo, best.text)


def _without_yo(name: str) -> str:
    return name.replace("ё", "е").replace("Ё", "Е")


def tidy_region(name: str) -> str:
    """Название региона без лишних заглавных: в GeoNames они расставлены вразнобой."""
    lowered = REGION_KIND.sub(lambda match: match[0].lower(), name)
    # «Кемеровская Область-Кузбасс»: второе имя региона отделяется тире, а не дефисом.
    return lowered.replace("область-", "область — ")


def read_destinations(folder: Path) -> list[dict]:
    """Населённые пункты из скачанных файлов: поля `Destination` и ключи поиска в `names`."""
    cities = [line.decode().rstrip("\r\n").split("\t") for line in _zip_lines(folder / CITIES)]
    cities = [row for row in cities if row[7] not in SKIPPED_CODES]

    # Код → (название GeoNames, идентификатор для поиска перевода).
    regions: dict[str, tuple[str, int]] = {}
    for line in (folder / REGIONS).read_text(encoding="utf-8").splitlines():
        code, name, _, geoname_id = line.split("\t")
        regions[code] = (name, int(geoname_id))
    countries: dict[str, tuple[str, int]] = {}
    for line in (folder / COUNTRIES).read_text(encoding="utf-8").splitlines():
        if line and not line.startswith("#"):
            row = line.split("\t")
            countries[row[0]] = (row[4].strip(), int(row[16] or 0))

    wanted = {int(row[0]) for row in cities}
    wanted.update(geoname_id for _, geoname_id in [*regions.values(), *countries.values()])
    russian, keys = read_names(folder / NAMES, wanted)

    def translated(entry: tuple[str, int] | None) -> str | None:
        return (pick_name(russian.get(entry[1], [])) or entry[0]) if entry else None

    region_names = {code: tidy_region(translated(entry)) for code, entry in regions.items()}
    country_names = {code: translated(entry) for code, entry in countries.items()} | COUNTRY_NAMES

    records = []
    for row in cities:
        name, ascii_name, country_code = row[1], row[2] or row[1], row[8]
        region_code = f"{country_code}.{row[10]}"
        has_country = region_code not in REGIONS_WITHOUT_COUNTRY
        name_ru = pick_name(
            russian.get(int(row[0]), []), earliest=country_code in EARLIEST_NAME_COUNTRIES, latin=name
        )
        records.append(
            {
                "id": int(row[0]),
                "name": name,
                "name_ru": name_ru,
                "region": region_names.get(region_code),
                "country_code": (country_code or None) if has_country else None,
                "country": country_names.get(country_code) if has_country else None,
                "location": f"SRID=4326;POINT({row[5]} {row[4]})",
                # Ноль в GeoNames означает, что население неизвестно.
                "population": int(row[14] or 0) or None,
                "feature_code": row[7],
                "names": keys.get(int(row[0]), {}) | {search_key(name): True, search_key(ascii_name): True},
            }
        )
    return records


# --- Загрузка ---


async def sync_destinations(session: AsyncSession, records: list[dict]) -> LoadReport:
    if not records:
        raise SystemExit("В файлах нет ни одного населённого пункта — база не изменена.")
    existing = set(await session.scalars(select(Destination.id)))
    ids = {record["id"] for record in records}

    statement = insert(Destination.__table__)
    statement = statement.on_conflict_do_update(
        index_elements=["id"],
        set_={column.name: column for column in statement.excluded if column.name != "id"},
    )
    done = 0
    for batch in batched(records, BATCH):
        await session.execute(statement, [{k: v for k, v in r.items() if k != "names"} for r in batch])
        done += len(batch)
        if done % (BATCH * 10) == 0 or done == len(records):
            print(f"Записано {done} из {len(records)}", flush=True)
    for batch in batched(existing - ids, BATCH):
        await session.execute(delete(Destination).where(Destination.id.in_(batch)))
    await _replace_names(session, records)
    await session.commit()

    # Без свежей статистики первые запросы после загрузки могли бы пойти мимо индексов.
    await session.execute(text("ANALYZE destinations, destination_names"))
    await session.commit()
    return LoadReport(added=len(ids - existing), updated=len(ids & existing), removed=len(existing - ids))


async def _replace_names(session: AsyncSession, records: list[dict]) -> None:
    """Переписывает таблицу названий. Строк почти миллион, поэтому они идут потоком COPY:
    так в несколько раз быстрее вставки, а транзакция остаётся общей."""
    await session.execute(delete(DestinationName))
    connection = await (await session.connection()).get_raw_connection()
    names = [(key, r["id"], is_main) for r in records for key, is_main in r["names"].items() if key]
    await connection.driver_connection.copy_records_to_table(
        DestinationName.__tablename__, records=names, columns=["key", "destination_id", "is_main"]
    )
    print(f"Записано названий: {len(names)}", flush=True)


async def main() -> None:
    parser = argparse.ArgumentParser(description="Load GeoNames populated places into the database")
    parser.add_argument("--refresh", action="store_true", help="скачать файлы заново, даже если они свежие")
    args = parser.parse_args()

    started = time.monotonic()
    download(DATA_DIR, args.refresh)
    print("Разбор файлов", flush=True)
    records = read_destinations(DATA_DIR)
    try:
        async with get_sessionmaker()() as session:
            report = await sync_destinations(session, records)
            total = await session.scalar(select(func.count()).select_from(Destination))
        # Ответы поиска, запомненные до загрузки, устарели.
        await invalidate_catalog()
    finally:
        await close_cache()
        await dispose_engine()
    print(
        f"Добавлено {report.added}, обновлено {report.updated}, удалено {report.removed}. "
        f"Всего населённых пунктов: {total}. Время: {time.monotonic() - started:.0f} с"
    )


if __name__ == "__main__":
    asyncio.run(main())
