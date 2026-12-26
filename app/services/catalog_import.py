"""Запись мест из открытых источников в каталог.

Загрузок две: файл каталога региона (`sync_places`) и город по запросу (`save_area`).
Каждая распоряжается только своими местами:

- места файла помечены `from_file`, места города записаны в `area_places`;
- исчезнувшее из источника место удаляется, когда оно не нужно больше никому: ни файлу,
  ни другой области; стоящее в поездке вместо этого снимается с публикации;
- место, которое добавил или правил модератор, не меняется и не удаляется никогда, а убранное
  им не возвращается, даже когда источник записал его под другим идентификатором;
- строка, на которую ссылается поездка, не становится другим местом: при сомнении она
  остаётся прежней либо скрывается, а найденное получает свою строку.
"""

import logging
import uuid
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable
from dataclasses import dataclass
from itertools import batched

from geoalchemy2 import Geometry
from geoalchemy2.shape import to_shape
from sqlalchemy import (
    ARRAY,
    BigInteger,
    ColumnElement,
    String,
    any_,
    cast,
    delete,
    exists,
    func,
    literal,
    or_,
    select,
)
from sqlalchemy import insert as plain_insert
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Area, AreaHotel, AreaPlace, Category, Hotel, Place, TripItem
from app.services.catalog_rules import (
    DUPLICATE_DISTANCE_M,
    SAME_WIKIDATA_REACH_M,
    PlaceIndex,
    different_items,
    is_another_place,
    normalize_name,
)
from app.services.geo import geog_point, haversine_m

log = logging.getLogger("planner.import")

# Происхождение мест, которыми распоряжается импорт.
IMPORTED_SOURCES = ("osm", "wikidata")
# Ключ блокировки: загрузки пишут каталог по одной, иначе две соседние области одновременно
# добавили бы одно и то же место.
_IMPORT_LOCK = 760_001
# На сколько градусов за крайними точками файла искать те же места: с запасом больше
# расстояния, на которое место может сдвинуться (`SAME_WIKIDATA_REACH_M`).
_REGION_MARGIN = 0.05
# Категория для мест, чью категорию администратор удалил.
_FALLBACK_CATEGORY = "sight"
_BATCH = 1000


@dataclass
class ImportReport:
    added: int = 0
    updated: int = 0
    # Чужое место: правил модератор либо им распоряжается файл — импорт пропустил.
    kept: int = 0
    removed: int = 0
    # Стоит в поездке — снято с публикации вместо удаления.
    hidden: int = 0
    total: int = 0


# --- Общее ---


def _point(record: dict) -> str:
    return f"SRID=4326;POINT({record['lon']} {record['lat']})"


def _fields(record: dict, category_id: int) -> dict:
    """Поля места, которые задаёт источник."""
    return {
        "name": record["name"][:300],
        "description": record["description"],
        "category_id": category_id,
        "location": _point(record),
        "address": (record["address"] or "")[:500] or None,
        "city": (record["city"] or "")[:200] or None,
        "opening_hours": (record["opening_hours"] or "")[:500] or None,
        "website": (record["website"] or "")[:1000] or None,
        "phone": (record["phone"] or "")[:100] or None,
        "wikipedia_url": record["wikipedia_url"],
        "wikidata_id": record["wikidata_id"],
        "image_url": record["image_url"],
        "popularity": record["popularity"],
        "source": record.get("source", "osm"),
        "osm_type": record["osm_type"],
        "osm_id": record["osm_id"],
    }


def _among(column, values: Iterable, item_type) -> ColumnElement[bool]:
    """Столбец равен одному из значений. Список уходит одним параметром: у запроса их число ограничено."""
    return column == any_(literal(list(values), ARRAY(item_type)))


def _with_source_ids(records: list[dict]) -> ColumnElement[bool]:
    return or_(
        _among(Place.osm_id, {r["osm_id"] for r in records if r["osm_id"] is not None}, BigInteger),
        _among(Place.wikidata_id, {r["wikidata_id"] for r in records if r["wikidata_id"]}, String),
    )


async def _locked_places(session: AsyncSession, condition: ColumnElement[bool]) -> list[Place]:
    """Места, которые могут измениться. Правка модератора и пункт поездки, появившиеся в эту
    минуту, дождутся конца загрузки, а не потеряются."""
    return list(await session.scalars(select(Place).where(condition).with_for_update(of=Place)))


def _known(place: Place) -> dict:
    """Сохранённое место в виде, который сравнивают правила каталога."""
    point = to_shape(place.location)
    return {
        "name": place.name,
        "category": place.category.slug,
        "lat": point.y,
        "lon": point.x,
        "wikidata_id": place.wikidata_id,
        "place": place,
    }


@dataclass
class _Match:
    place: Place | None = None
    # Место узнано только по названию рядом: возможно, это другой объект по соседству.
    by_name: bool = False
    in_trip: bool = False


async def _match(
    session: AsyncSession,
    records: list[dict],
    places: list[Place],
    twins: list[Place],
    is_ours: Callable[[Place], bool],
) -> list[_Match]:
    """Находит каждой записи её место в базе.

    Место из OpenStreetMap опознаётся по её идентификатору, место из Wikidata — по своему.
    Среди `twins` ищется ещё и то же самое место под другим идентификатором: с той же записью
    Wikidata либо с тем же названием рядом. `is_ours` говорит, вправе ли импорт менять место.
    """
    by_osm = {(p.osm_type, p.osm_id): p for p in places if p.osm_id is not None}
    by_wikidata = {p.wikidata_id: p for p in places if p.osm_id is None and p.wikidata_id}
    in_trips = await _in_trips(session, places + twins)
    is_replaced = _replacement_check(records)
    found = [_Match() for _ in records]
    taken: set[uuid.UUID] = set()
    replaced: list[tuple[_Match, dict, Place]] = []

    def take(match: _Match, place: Place, by_name: bool = False) -> None:
        match.place, match.by_name, match.in_trip = place, by_name, place.id in in_trips
        taken.add(place.id)

    for match, record in zip(found, records, strict=True):
        if record.get("source", "osm") != "osm":
            place = by_wikidata.get(record["wikidata_id"])
        else:
            place = by_osm.get((record["osm_type"], record["osm_id"]))
            if place is not None and (
                is_replaced(_known(place), record)
                if is_ours(place)
                # Убранное место не заслоняет другое, которому достался его идентификатор.
                else place.removed_at is not None and different_items(_known(place), record)
            ):
                replaced.append((match, record, place))
                continue
        if place is not None:
            take(match, place)

    # Идентификатор переходит к новому месту, а прежнее остаётся самим собой. Записать это
    # нужно заранее: идентификатор в каталоге один.
    for _, _, place in replaced:
        place.osm_type = place.osm_id = None
    await session.flush()
    candidates = list({p.id: p for p in (*twins, *(place for _, _, place in replaced))}.values())
    # Модератор мог убрать лишнюю карточку, оставив вторую: сначала узнаётся оставшаяся.
    candidates.sort(key=lambda p: p.removed_at is not None)

    # Сначала все совпадения по Wikidata: иначе место досталось бы одноимённому соседу.
    twin_by_wikidata = {
        p.wikidata_id: _known(p) for p in reversed(candidates) if p.wikidata_id and p.id not in taken
    }
    for match, record in zip(found, records, strict=True):
        twin = twin_by_wikidata.get(record["wikidata_id"])
        if match.place is None and twin is not None and twin["place"].id not in taken:
            distance = haversine_m(record["lat"], record["lon"], twin["lat"], twin["lon"])
            if distance <= SAME_WIKIDATA_REACH_M:
                take(match, twin["place"])

    index = PlaceIndex(_known(p) for p in candidates if p.id not in taken)
    for match, record in zip(found, records, strict=True):
        twin = index.find(record) if match.place is None else None
        if twin is not None and twin["place"].id not in taken:
            take(match, twin["place"], by_name=True)

    # Объект просто переименовали: строку, которая никому не нужна, занимает он же, иначе в
    # соседней области до её обновления стояли бы две карточки.
    for match, record, place in replaced:
        free = match.place is None and place.id not in taken and place.id not in in_trips
        if free and not different_items(_known(place), record):
            take(match, place)
    return found


def _replacement_check(records: list[dict]) -> Callable[[dict, dict], bool]:
    """Проверка, что объект с прежним идентификатором — уже другое место. Помимо самих двух
    записей она смотрит, не нашлось ли прежнее место среди `records` под другим идентификатором."""
    items = {r["wikidata_id"] for r in records}
    namesakes: dict[str, list[dict]] = defaultdict(list)
    for record in records:
        namesakes[normalize_name(record["name"])].append(record)

    def is_replaced(saved: dict, record: dict) -> bool:
        if is_another_place(saved, record):
            return True
        if saved["wikidata_id"]:
            return not record["wikidata_id"] and saved["wikidata_id"] in items
        name = normalize_name(saved["name"])
        return name != normalize_name(record["name"]) and any(
            haversine_m(saved["lat"], saved["lon"], other["lat"], other["lon"]) < DUPLICATE_DISTANCE_M
            for other in namesakes[name]
        )

    return is_replaced


def _update(place: Place, fields: dict, in_trip: bool) -> None:
    """Обновляет место сведениями источника и возвращает в каталог, если оно было скрыто."""
    if in_trip and not fields["wikidata_id"]:
        # Без записи Wikidata следующая загрузка не отличила бы место от одноимённого соседа.
        fields = fields | {"wikidata_id": place.wikidata_id}
    for field, value in (fields | {"is_published": True}).items():
        setattr(place, field, value)


async def _in_trips(session: AsyncSession, places: Iterable[Place]) -> set[uuid.UUID]:
    """Какие из мест стоят в поездках."""
    condition = _among(TripItem.place_id, [p.id for p in places], Place.id.type)
    return set(await session.scalars(select(TripItem.place_id).where(condition)))


async def _remove_or_hide(session: AsyncSession, stale: list[Place], report: ImportReport) -> list[Place]:
    """Удаляет места, а стоящие в поездках снимает с публикации и возвращает."""
    in_trips = await _in_trips(session, stale)
    hidden = [place for place in stale if place.id in in_trips]
    for place in hidden:
        place.is_published = False
    for place in stale:
        if place.id not in in_trips:
            await session.delete(place)
    report.hidden += len(hidden)
    report.removed += len(stale) - len(hidden)
    return hidden


async def _start(session: AsyncSession) -> dict[str, int]:
    """Начинает загрузку: занимает каталог до конца транзакции, возвращает категории."""
    await session.execute(select(func.pg_advisory_xact_lock(_IMPORT_LOCK)))
    return {slug: id for slug, id in await session.execute(select(Category.slug, Category.id))}


# --- Файл каталога региона ---


async def sync_places(session: AsyncSession, records: list[dict]) -> ImportReport:
    """Приводит места файла в базе в соответствие с `records`. Места, загруженные по запросу,
    не затрагиваются; место, которое есть и там, и там, переходит в распоряжение файла."""
    categories = await _start(session)
    unknown = sorted({r["category"] for r in records} - categories.keys())
    if unknown:
        raise LookupError(f"Unknown categories: {', '.join(unknown)}")

    places = await _locked_places(session, or_(Place.from_file, _with_source_ids(records)))
    twins = []
    if records:
        lats, lons = [r["lat"] for r in records], [r["lon"] for r in records]
        region = func.ST_Expand(
            func.ST_MakeEnvelope(min(lons), min(lats), max(lons), max(lats), 4326), _REGION_MARGIN
        )
        # Места модератора — тоже: правленое не задвоится, а убранное не вернётся.
        twins = await _locked_places(
            session,
            or_(Place.from_file.is_(False), Place.source.not_in(IMPORTED_SOURCES))
            & func.ST_Intersects(cast(Place.location, Geometry), region),
        )

    report = ImportReport()
    matched: set[uuid.UUID] = set()
    matches = await _match(session, records, places, twins, lambda p: p.source in IMPORTED_SOURCES)
    for record, match in zip(records, matches, strict=True):
        place = match.place
        fields = _fields(record, categories[record["category"]]) | {"from_file": True}
        if place is not None and place.source not in IMPORTED_SOURCES:
            matched.add(place.id)
            report.kept += 1
            continue
        # Поездка указывает на объект города, а в файле, возможно, его одноимённый сосед.
        if place is None or (match.by_name and match.in_trip):
            session.add(Place(**fields))
            report.added += 1
            continue
        matched.add(place.id)
        # Место могло быть снято с публикации прошлым импортом, пока его не было в файле.
        _update(place, fields, match.in_trip)
        report.updated += 1

    stale = [p for p in places if p.from_file and p.source in IMPORTED_SOURCES and p.id not in matched]
    in_areas = await _in_areas(session, stale)
    for place in stale:
        if place.id in in_areas:
            place.from_file = False
    await _remove_or_hide(session, [p for p in stale if p.id not in in_areas], report)

    await session.commit()
    report.total = await session.scalar(select(func.count()).select_from(Place)) or 0
    return report


async def _in_areas(
    session: AsyncSession, places: list[Place], other_than: uuid.UUID | None = None
) -> set[uuid.UUID]:
    """Какие из мест найдены при загрузке областей (кроме `other_than`)."""
    condition = _among(AreaPlace.place_id, [p.id for p in places], Place.id.type)
    if other_than is not None:
        condition &= AreaPlace.area_id != other_than
    return set(await session.scalars(select(AreaPlace.place_id).where(condition)))


# --- Город по запросу ---


def _is_ours(place: Place) -> bool:
    """Вправе ли загрузка города менять место: не правил ли его модератор, не ведёт ли его файл."""
    return place.source in IMPORTED_SOURCES and not (place.from_file and place.is_published)


async def save_area(
    session: AsyncSession,
    area: Area,
    lat: float,
    lon: float,
    radius_km: float,
    records: list[dict],
    hotels: list[dict],
) -> ImportReport:
    """Приводит места и отели области в соответствие с источниками. Транзакцию завершает
    вызывающий: места появляются в каталоге вместе с готовностью области."""
    categories = await _start(session)
    report = ImportReport()
    circle = func.ST_DWithin(Place.location, geog_point(lat, lon), radius_km * 1000 + SAME_WIKIDATA_REACH_M)
    before = set(await session.scalars(select(AreaPlace.place_id).where(AreaPlace.area_id == area.id)))
    places = await _locked_places(
        session, or_(circle, _with_source_ids(records), _among(Place.id, before, Place.id.type))
    )

    matched: set[uuid.UUID] = set()
    matches = await _match(session, records, places, places, _is_ours)
    for record, match in zip(records, matches, strict=True):
        place = match.place
        category_id = categories.get(record["category"]) or categories.get(_FALLBACK_CATEGORY)
        if category_id is None:
            log.warning("no category for %s, skipped", record["category"])
            continue
        fields = _fields(record, category_id)
        if place is None:
            place = Place(id=uuid.uuid4(), **fields)
            session.add(place)
            report.added += 1
        elif not _is_ours(place):
            report.kept += 1
        elif match.by_name and (match.in_trip or (place.wikidata_id and not record["wikidata_id"])):
            # Второй объект того же места (точка и контур) нового о нём не скажет, а поездку,
            # окажись он соседом, перевёл бы на другое место.
            place.is_published = True
            report.kept += 1
        else:
            _update(place, fields, match.in_trip)
            report.updated += 1
        matched.add(place.id)

    gone = [p for p in places if p.id in before - matched]
    needed = await _in_areas(session, gone, other_than=area.id)
    stale = [p for p in gone if p.source in IMPORTED_SOURCES and not p.from_file and p.id not in needed]
    # Скрытое место остаётся за областью: следующая загрузка вернёт его либо удалит.
    hidden = await _remove_or_hide(session, stale, report)
    await session.flush()

    await session.execute(delete(AreaPlace).where(AreaPlace.area_id == area.id))
    links = [{"area_id": area.id, "place_id": id} for id in (*matched, *(p.id for p in hidden))]
    if links:
        await session.execute(plain_insert(AreaPlace), links)

    # Столько мест покажет каталог в круге области: вместе с добавленными модератором.
    inside = func.ST_DWithin(Place.location, geog_point(lat, lon), radius_km * 1000)
    area.places_count = (
        await session.scalar(select(func.count()).select_from(Place).where(Place.is_published, inside)) or 0
    )
    area.hotels_count = await _save_hotels(session, area.id, hotels)
    return report


async def _save_hotels(session: AsyncSession, area_id: uuid.UUID, hotels: Collection[dict]) -> int:
    ids: list[uuid.UUID] = []
    for batch in batched(hotels, _BATCH):
        rows = [
            {
                "id": uuid.uuid4(),
                "name": hotel["name"][:300],
                "kind": hotel["kind"],
                "location": _point(hotel),
                "address": (hotel["address"] or "")[:500] or None,
                "stars": hotel["stars"],
                "osm_type": hotel["osm_type"],
                "osm_id": hotel["osm_id"],
            }
            for hotel in batch
        ]
        statement = insert(Hotel).values(rows)
        statement = statement.on_conflict_do_update(
            index_elements=[Hotel.osm_type, Hotel.osm_id],
            set_={
                name: statement.excluded[name] for name in ("name", "kind", "location", "address", "stars")
            },
        ).returning(Hotel.id)
        ids += await session.scalars(statement)

    before = list(await session.scalars(select(AreaHotel.hotel_id).where(AreaHotel.area_id == area_id)))
    await session.execute(delete(AreaHotel).where(AreaHotel.area_id == area_id))
    if ids:
        await session.execute(plain_insert(AreaHotel), [{"area_id": area_id, "hotel_id": id} for id in ids])
    # Отели этой области, которых больше нет ни в ней, ни в соседних.
    await session.execute(
        delete(Hotel).where(
            _among(Hotel.id, before, Hotel.id.type), ~exists().where(AreaHotel.hotel_id == Hotel.id)
        )
    )
    return len(ids)
