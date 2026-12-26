"""Направления поездок: поиск населённых пунктов по названию и по точке на карте.

Справочник собран из GeoNames и загружается отдельно (scripts/load_destinations.py).
Пока он не загружен, таблица пуста: поиск ничего не находит, а точка с подписью
возвращается как есть.
"""

import re
import unicodedata

from geoalchemy2.shape import to_shape
from sqlalchemy import ColumnElement, and_, case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.cache import cached_catalog
from app.core.errors import NotFoundError
from app.models.destination import Destination, DestinationName
from app.schemas.destination import DestinationOut
from app.services.geo import geog_point

# Радиус подбора мест по населению: (население не больше, километры).
RADIUS_STEPS = ((5_000, 3.0), (50_000, 5.0), (300_000, 8.0), (1_000_000, 12.0))
LARGEST_CITY_RADIUS_KM = 15.0
UNKNOWN_POPULATION_RADIUS_KM = 5.0

# Дальше этого от точки на карте населённый пункт уже не считается «тем самым».
RESOLVE_REACH_KM = 25.0
# Когда пункт считается районом большого города: с какого населения город большой
# и во сколько раз он должен быть многолюднее.
BIG_CITY_POPULATION = 300_000
DISTRICT_RATIO = 5

# Запрос такой длины обычно ещё не дописан, и полное совпадение с ним чаще случайно.
SHORT_QUERY = 3
# Среди скольких первых строк полное совпадение видно и тогда.
VISIBLE_ROWS = 5

# Дефисы и апострофы пишут по-разному или пропускают; нулевой символ база не принимает.
_KEY_CHARS = str.maketrans(
    {**dict.fromkeys("-‐‑–—\0", " "), **dict.fromkeys("'’‘ʼʻ`´", None), "ё": "е"},
)
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
# Символ, который при побайтовом сравнении идёт после любого другого.
_LAST_CHAR = "\U0010ffff"


def radius_km(population: int | None) -> float:
    if population is None:
        return UNKNOWN_POPULATION_RADIUS_KM
    return next((radius for limit, radius in RADIUS_STEPS if population <= limit), LARGEST_CITY_RADIUS_KM)


def _radius_km_sql() -> ColumnElement[float]:
    """То же правило, что `radius_km`, выражением для запроса."""
    return case(
        (Destination.population.is_(None), UNKNOWN_POPULATION_RADIUS_KM),
        *((Destination.population <= limit, radius) for limit, radius in RADIUS_STEPS),
        else_=LARGEST_CITY_RADIUS_KM,
    )


def search_key(text: str) -> str:
    """Название в виде для сравнения: без регистра, различия «е» и «ё», дефисов и апострофов.
    Одинаково применяется к справочнику при загрузке и к запросу при поиске."""
    folded = unicodedata.normalize("NFC", text).casefold()
    return " ".join(folded.translate(_KEY_CHARS).split())


async def search(session: AsyncSession, q: str, limit: int) -> list[dict]:
    """Населённые пункты, название которых начинается с `q`: сначала полные совпадения, потом
    похожие; внутри обеих частей — от крупных к мелким. По трём буквам и меньше крупные города
    важнее («мос» — Москва, а не Мос), но полное совпадение остаётся среди первых пяти.

    Отбор идёт в три очереди:
    1. полные совпадения, не больше половины выдачи, — иначе «Плёс» терялся бы за городами на «Плес…»;
    2. основные и русские названия;
    3. названия на других языках — только на оставшиеся места: по двум-трём буквам
       среди них находится много случайного.
    """
    key = search_key(q)
    if not key:
        return []
    starts = and_(DestinationName.key >= key, DestinationName.key < key + _LAST_CHAR)

    def by_size(destination: Destination) -> tuple[int, int]:
        return -(destination.population or 0), destination.id

    async def load() -> list[dict]:
        short = len(key) <= SHORT_QUERY
        visible = min(VISIBLE_ROWS, limit) if short else limit
        # У короткого запроса полным совпадениям достаётся меньше половины видимых строк.
        exact = await _largest(session, DestinationName.key == key, max(1, visible // 2))
        chosen = {destination.id: destination for destination in exact}
        for condition, quota in (
            (and_(starts, DestinationName.is_main), limit),
            (starts, limit),
        ):
            if len(chosen) < limit:
                for destination in await _largest(session, condition, quota):
                    chosen.setdefault(destination.id, destination)
        similar = list(chosen.values())[len(exact) : limit]
        similar.sort(key=by_size)
        found = [*exact, *similar]
        if short:
            found[:visible] = sorted(found[:visible], key=by_size)
        return [_out(destination).model_dump() for destination in found]

    return await cached_catalog(f"destinations:{limit}:{key}", load)


async def _largest(session: AsyncSession, name: ColumnElement[bool], limit: int) -> list[Destination]:
    rows = await session.scalars(
        select(Destination)
        .where(Destination.id.in_(select(DestinationName.destination_id).where(name)))
        .order_by(Destination.population.desc().nulls_last(), Destination.id)
        .limit(limit)
    )
    return list(rows)


async def get(session: AsyncSession, destination_id: int) -> DestinationOut:
    destination = await session.get(Destination, destination_id)
    if destination is None:
        raise NotFoundError("Destination not found")
    return _out(destination)


async def resolve(session: AsyncSession, lat: float, lon: float, name: str | None) -> DestinationOut:
    """Населённый пункт для точки на карте: названный подписью `name`, а если такого рядом нет —
    тот, в радиус которого точка попадает, или просто ближайший."""
    # Управляющие символы — не часть подписи; нулевой к тому же не принимает база.
    label = " ".join(_CONTROL.sub(" ", name or "").split())
    origin = geog_point(lat, lon)
    destination = await _near(session, origin, search_key(label))
    if destination is not None:
        return _out(destination)
    if not label:
        raise NotFoundError("No destination near this point")
    return DestinationOut(
        id=None,
        name=label,
        region=None,
        country_code=None,
        country=None,
        lat=lat,
        lon=lon,
        population=None,
        radius_km=radius_km(None),
    )


async def _near(session: AsyncSession, origin: ColumnElement, key: str) -> Destination | None:
    # Расстояния по типу geography считаются по поверхности Земли, поэтому 180-й меридиан
    # ничего не разрывает.
    distance_km = func.ST_Distance(Destination.location, origin) / 1000
    # Среди накрывающих точку расстояние сравнивается с радиусом: иначе на окраине большого
    # города выбиралось бы соседнее село, центр которого чуть ближе.
    share = distance_km / _radius_km_sql()
    nearest = (case((share <= 1, share), else_=None).asc().nulls_last(), distance_km, Destination.id)
    nearby = (
        select(Destination)
        .where(func.ST_DWithin(Destination.location, origin, RESOLVE_REACH_KM * 1000))
        .order_by(*nearest)
        .limit(1)
    )
    if not key:
        return await session.scalar(nearby)

    named = nearby.join(DestinationName, DestinationName.destination_id == Destination.id).where(
        DestinationName.key == key
    )
    destination = await session.scalar(
        named.order_by(None).order_by(DestinationName.is_main.desc(), *nearest)
    )
    if destination is not None:
        return destination
    destination = await session.scalar(nearby)
    if destination is None:
        return None
    # Подпись ничего не подсказала. Тогда район большого города уступает самому городу: районом
    # считается пункт того же региона внутри радиуса города, который многолюднее в разы.
    # Соседи сопоставимого размера, другого региона или страны остаются самостоятельными.
    city = await session.scalar(
        select(Destination)
        .where(
            Destination.population > max(BIG_CITY_POPULATION, DISTRICT_RATIO * (destination.population or 0)),
            Destination.country_code.is_not_distinct_from(destination.country_code),
            Destination.region.is_not_distinct_from(destination.region),
            func.ST_DWithin(Destination.location, origin, LARGEST_CITY_RADIUS_KM * 1000),
            share <= 1,
            func.ST_Distance(Destination.location, destination.location) / 1000 <= _radius_km_sql(),
        )
        .order_by(Destination.population.desc(), Destination.id)
        .limit(1)
    )
    return city or destination


def _out(destination: Destination) -> DestinationOut:
    point = to_shape(destination.location)
    return DestinationOut(
        id=destination.id,
        name=destination.name_ru or destination.name,
        region=destination.region,
        country_code=destination.country_code,
        country=destination.country,
        lat=point.y,
        lon=point.x,
        population=destination.population,
        radius_km=radius_km(destination.population),
    )
