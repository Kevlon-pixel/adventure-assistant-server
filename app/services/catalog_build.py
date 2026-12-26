"""Сборка мест каталога из данных OpenStreetMap, Wikidata и Википедии.

Общая часть двух загрузок: каталога региона из выгрузки (`scripts/fetch_osm.py`) и города
по запросу (`area_loader.py`). Отличия второй включает `worldwide`: русское название не
обязательно, описание берётся только из русской Википедии, отели местами не считаются.
"""

import math
import re
from dataclasses import dataclass
from urllib.parse import quote

from app.core.types import HotelKind
from app.services.catalog_rules import (
    ADDITION_MIN_SITELINKS,
    PlaceIndex,
    category_by_name,
    drop_duplicates,
    drop_junk,
    has_cyrillic,
    is_former,
    is_institution,
    is_russian,
    item_is_gone,
    link_by_proximity,
    local_name,
    looks_gone,
    signature_descriptions,
    strip_disambiguation,
    wikidata_category,
    wikidata_excluded,
)
from app.services.geo import haversine_m
from app.services.sources import Sources

HOTEL_KINDS = frozenset(HotelKind)
# Класс Wikidata «гостиница»: известный отель не должен вернуться в каталог через неё.
WIKIDATA_HOTEL = "Q27686"
# Карусели парков и вольеры зоопарков: в OpenStreetMap это тоже достопримечательности.
RIDE_KEY = "attraction"
# Пометки о сносе. Дата `end_date` для этого не годится: у Елисейского дворца это конец стройки.
_RAZED_KEYS = ("razed", "demolished", "destroyed")
# Признаки значимости: статья, охрана, историческая ценность, вид музея.
_NOTABLE_KEYS = ("wikipedia", "heritage", "historic", "museum", RIDE_KEY)
# Сведения, которых не бывает у безымянной метки: место с ними настоящее, даже если названо
# одним общим словом.
_PROOF_KEYS = (
    *("website", "contact:website", "phone", "contact:phone", "opening_hours"),
    *("description", "description:ru", "addr:street", "heritage", "start_date"),
)
_WIKIDATA_ID = re.compile(r"Q\d+")
_STARS = re.compile(r"([1-5])\s*(?:S|\*)?", re.IGNORECASE)

TOURISM_VALUES = {"attraction", "museum", "gallery", "viewpoint", "zoo", "theme_park", "aquarium"}
HISTORIC_VALUES = {
    "castle",
    "fort",
    "city_gate",
    "ruins",
    "archaeological_site",
    "manor",
    "tower",
    "monument",
}
# На каком расстоянии объект ещё относится к населённому пункту, метры.
SETTLEMENT_REACH_M = {"city": 12_000, "town": 4_000}
DESCRIPTION_MAX_CHARS = 1500


def classify(tags: dict) -> str | None:
    """Категория каталога по тегам OSM. Порядок проверок — от конкретного к общему."""
    tourism, historic = tags.get("tourism"), tags.get("historic")
    if tourism == "museum":
        return "museum"
    if historic in ("castle", "fort"):
        return "castle"
    if tags.get("amenity") == "place_of_worship":
        return "religion"
    if tourism in ("zoo", "theme_park", "aquarium"):
        return "entertainment"
    if tourism == "viewpoint":
        return "viewpoint"
    if tags.get("natural") == "beach":
        return "beach"
    if tags.get("boundary") == "national_park" or tags.get("leisure") == "nature_reserve":
        return "nature"
    if tags.get("leisure") in ("park", "garden"):
        return "park"
    if tourism in ("gallery", "artwork"):
        return "art"
    if historic in ("monument", "memorial"):
        return "monument"
    if historic in ("ruins", "archaeological_site"):
        return "history"
    if historic in ("city_gate", "manor", "tower") or tags.get("man_made") == "lighthouse":
        return "architecture"
    if tourism == "attraction":
        if tags.get("natural"):
            return "nature"
        if tags.get("building") or historic:
            return "architecture"
        return "sight"
    return None


def is_wanted(tags: dict) -> bool:
    """Отбор объектов. Массовые типы (мемориалы, храмы, парки, арт-объекты) берутся только
    при наличии записи в Wikidata: иначе каталог тонет в тысячах табличек и скверов."""
    if "name" not in tags:
        return False
    if tags.get("tourism") in TOURISM_VALUES or tags.get("historic") in HISTORIC_VALUES:
        return True
    if tags.get("natural") == "beach" or tags.get("boundary") == "national_park":
        return True
    if tags.get("man_made") == "lighthouse":
        return True
    if "wikidata" not in tags:
        return False
    return (
        tags.get("historic") == "memorial"
        or tags.get("tourism") == "artwork"
        or tags.get("amenity") == "place_of_worship"
        or tags.get("leisure") in ("park", "garden", "nature_reserve")
    )


def is_wanted_worldwide(tags: dict) -> bool:
    """Отбор для города в любой стране: отели хранятся отдельно, карусели и вольеры нужны
    только известные, снесённое — не нужно."""
    if tags.get("tourism") in HOTEL_KINDS or (RIDE_KEY in tags and "wikidata" not in tags):
        return False
    if any(tags.get(key, "no") != "no" for key in _RAZED_KEYS):
        return False
    return is_wanted(tags)


def _is_art_shop(tags: dict, wikidata_id: str | None) -> bool:
    """Художественный салон: галерея, о значимости которой ничто не говорит. В большом городе
    их сотни. Музей, отмеченный галереей, узнаётся по названию."""
    if tags.get("tourism") != "gallery" or wikidata_id or any(key in tags for key in _NOTABLE_KEYS):
        return False
    return all(category_by_name(name) != "museum" for name in _other_names(tags))


def commons_url(filename: str) -> str:
    return (
        f"https://commons.wikimedia.org/wiki/Special:FilePath/{quote(filename.replace(' ', '_'))}?width=1000"
    )


def trim_description(text: str) -> str:
    if len(text) <= DESCRIPTION_MAX_CHARS:
        return text
    cut = text[:DESCRIPTION_MAX_CHARS]
    # Обрезаем по концу предложения, чтобы текст не обрывался на полуслове.
    end = max(cut.rfind(". "), cut.rfind(".\n"))
    return cut[: end + 1] if end > DESCRIPTION_MAX_CHARS // 2 else cut.rstrip() + "…"


# Выше этой оценки шкала сжимается: к единице она приближается, но не достигает её.
_FAMOUS = 0.7
# Разница между равными по известности местами: сотни таких шагов меньше одного деления шкалы.
_TIE_STEP = 1e-7
# Куда приходят как в достопримечательность; смотровых площадок и галерей слишком много.
_VISITED_VALUES = {"attraction", "museum", "zoo", "theme_park", "aquarium"}
# Категории, при которых теги не говорят, что за заведение внутри.
_UNCLEAR_KINDS = {None, "sight", "architecture"}


def popularity(tags: dict, wikidata: dict | None) -> float:
    """Известность от 0 до 1. Главный сигнал — число языковых разделов Википедии
    со статьёй об объекте: о значимых местах пишут на многих языках.

    Статья засчитывается, только если она о самом месте: у записи Wikidata есть координаты
    и нет численности населения. Иначе эталон метра оказался бы известнее Лувра, а музей
    городка получил бы известность городка. Учреждению — университету,
    парламенту — она засчитывается наполовину: пишут о нём, а не о здании. Так же с остатками
    разрушенного: знаменита Бастилия, а не несколько её камней.
    """
    score = 0.15
    institution = wikidata is not None and classify(tags) in _UNCLEAR_KINDS and is_institution(tags, wikidata)
    if tags.get("tourism") in _VISITED_VALUES and not institution:
        score += 0.1
    if wikidata is not None:
        about_place = "P625" in wikidata["properties"] and "P1082" not in wikidata["properties"]
        links = wikidata["sitelinks"] if about_place else 0
        fame = 0.55 * math.log1p(links) / math.log1p(40)
        score += 0.15 + (fame / 2 if institution or is_former(wikidata) else fame)
    elif tags.get("wikipedia"):
        score += 0.15
    if tags.get("website") or tags.get("contact:website"):
        score += 0.02
    if score > _FAMOUS:
        rest = 1 - _FAMOUS
        score = 1 - rest * math.exp((_FAMOUS - score) / rest)
    return round(score, 4)


def nearest_settlement(lat: float, lon: float, settlements: list[dict]) -> str | None:
    best_name, best_distance = None, float("inf")
    for settlement in settlements:
        distance = haversine_m(lat, lon, settlement["lat"], settlement["lon"])
        if distance <= SETTLEMENT_REACH_M[settlement["kind"]] and distance < best_distance:
            best_name, best_distance = settlement["name"], distance
    return best_name


def wikidata_tag(tags: dict) -> str | None:
    # Изредка в теге несколько записей через точку с запятой — берётся первая.
    match = _WIKIDATA_ID.match(tags.get("wikidata", ""))
    return match.group() if match else None


def wikipedia_url(title: str) -> str:
    return f"https://ru.wikipedia.org/wiki/{quote(title.replace(' ', '_'))}"


def street_address(tags: dict) -> str | None:
    street, house = tags.get("addr:street"), tags.get("addr:housenumber")
    return f"{street}, {house}" if street and house else street


def display_name(tags: dict, info: dict | None, wiki_title: str | None, worldwide: bool) -> str:
    """Русское название, а если его нет ни в одном источнике — местное."""
    if name_ru := tags.get("name:ru"):
        return name_ru
    if worldwide:
        if is_russian(tags):
            return tags["name"]
    elif has_cyrillic(tags["name"]):
        return tags["name"]
    # Название не по-русски при наличии русской статьи заменяем её заголовком.
    if wiki_title:
        return strip_disambiguation(wiki_title)
    if not worldwide:
        return tags["name"]
    label = (info or {}).get("label")
    return label if label and has_cyrillic(label) else local_name(tags)


def _other_names(tags: dict) -> tuple[str, ...]:
    """Все названия объекта: на каком из них он найдётся в другом источнике, неизвестно."""
    keys = ("name", "name:ru", "name:en")
    return tuple(dict.fromkeys(tags[key] for key in keys if tags.get(key)))


# --- Отели ---


def is_hotel(tags: dict) -> bool:
    return tags.get("tourism") in HOTEL_KINDS and "name" in tags


def _stars(tags: dict) -> int | None:
    """Число звёзд. Значения вроде «3.5» и «luxury» звёздами не считаются."""
    match = _STARS.fullmatch(tags.get("stars", "").strip())
    return int(match.group(1)) if match else None


def build_hotels(elements: list[dict]) -> list[dict]:
    """Отели из объектов OpenStreetMap. Точка и контур одного отеля дают одну запись."""
    hotels = [
        {
            "osm_type": element["type"],
            "osm_id": element["id"],
            "name": tags.get("name:ru") or local_name(tags),
            "category": "hotel",
            "kind": tags["tourism"],
            "lat": round(element["lat"], 6),
            "lon": round(element["lon"], 6),
            "address": street_address(tags),
            "stars": _stars(tags),
        }
        for element in elements
        if is_hotel(tags := element["tags"])
    ]
    # Из двух записей остаётся та, о которой известно больше.
    hotels.sort(key=lambda h: (h["stars"] is None, h["address"] is None))
    return drop_duplicates(hotels)


# --- Места ---


@dataclass(frozen=True)
class Details:
    """Сведения о местах из Wikidata и Википедии."""

    # Объекты Wikidata в регионе по идентификатору.
    region: dict[str, dict]
    # Скольким местам без ссылки на Wikidata её подобрали.
    linked: int
    # Широко известные места, которых в OpenStreetMap нет вовсе.
    additions: list[dict]
    entities: dict[str, dict]
    intros: dict[str, str]


async def fetch_details(
    sources: Sources, objects: list[dict], where: str, worldwide: bool, taken: frozenset[str] = frozenset()
) -> Details:
    """Собирает сведения об объектах `objects`; `where` — условие региона для Wikidata,
    `taken` — записи Wikidata, которые уже заняты отелями.
    Объектам без ссылки на Wikidata дописывает подобранную в ключ `wikidata`."""
    region = await sources.wikidata_region(where)

    # Местам без ссылки на Wikidata ищем объект рядом и с тем же названием.
    tagged = {wikidata_tag(o["tags"]) for o in objects} - {None}
    untagged = [o for o in objects if wikidata_tag(o["tags"]) is None]
    free = [i for i in region if i["id"] not in tagged | taken and not wikidata_excluded(i["classes"])]
    if worldwide:
        for item in region:
            item["names"] = (item["name_en"],) if item["name_en"] else ()
    linked = link_by_proximity(
        [
            {
                "name": o["tags"].get("name:ru") or o["tags"]["name"],
                "lat": o["lat"],
                "lon": o["lon"],
                "names": _other_names(o["tags"]) if worldwide else (),
            }
            for o in untagged
        ],
        free,
    )
    for index, item in linked.items():
        untagged[index]["wikidata"] = item["id"]
    used = tagged | {item["id"] for item in linked.values()}
    additions = [
        i
        for i in region
        if i["id"] not in used
        and i["id"] not in taken
        and i["sitelinks"] >= ADDITION_MIN_SITELINKS
        and wikidata_category(i["classes"], i["name"])
        and not (worldwide and WIKIDATA_HOTEL in i["classes"])
    ]

    entities = await sources.wikidata_entities(sorted(used | {item["id"] for item in additions}))
    titles = {w["ruwiki"] for w in entities.values() if w["ruwiki"]}
    for element in objects:
        tag = element["tags"].get("wikipedia", "")
        if tag.startswith("ru:"):
            titles.add(tag[3:])
    intros = await sources.wikipedia_intros(sorted(titles))
    return Details({i["id"]: i for i in region}, len(linked), additions, entities, intros)


def build_places(
    objects: list[dict], settlements: list[dict], details: Details, worldwide: bool = False
) -> list[dict]:
    """Записи каталога по убыванию известности. В большом городе это секунды счёта."""
    signatures = signature_descriptions(
        [o["tags"].get("description:ru") or o["tags"].get("description") for o in objects]
    )

    places: list[dict] = []
    seen_wikidata: set[str] = set()
    for element in objects:
        tags = element["tags"]
        lat, lon = element["lat"], element["lon"]

        wikidata_id = wikidata_tag(tags) or element.get("wikidata")
        # Один и тот же объект бывает отмечен и точкой, и контуром — оставляем первый.
        if wikidata_id:
            if wikidata_id in seen_wikidata:
                continue
            seen_wikidata.add(wikidata_id)
        if worldwide and _is_art_shop(tags, wikidata_id):
            continue
        info = details.entities.get(wikidata_id) if wikidata_id else None

        wiki_title = (info or {}).get("ruwiki")
        if not wiki_title and tags.get("wikipedia", "").startswith("ru:"):
            wiki_title = tags["wikipedia"][3:]
        own_description = tags.get("description:ru") or tags.get("description")
        signed = own_description in signatures
        description = details.intros.get(wiki_title) if wiki_title else None
        if not description and not worldwide:
            description = (info or {}).get("description") or (None if signed else own_description)

        image = None
        if info and info["image"]:
            image = commons_url(info["image"])
        elif tags.get("wikimedia_commons", "").startswith("File:"):
            image = commons_url(tags["wikimedia_commons"][5:])

        name = display_name(tags, info, wiki_title, worldwide)

        # Одна лишь отметка «достопримечательность» о виде места ничего не говорит —
        # его подсказывают класс объекта в Wikidata и слова названия.
        category = classify(tags)
        bare = category == "sight"
        if bare:
            classes = details.region.get(wikidata_id, {}).get("classes", set())
            category = wikidata_category(classes, name) or category_by_name(name)
            if not category and worldwide:
                category = category_by_name(tags.get("name:en", ""))

        place = {
            "source": "osm",
            "osm_type": element["type"],
            "osm_id": element["id"],
            "name": name,
            "category": category or "sight",
            "lat": round(lat, 6),
            "lon": round(lon, 6),
            "description": trim_description(description) if description else None,
            "address": street_address(tags),
            # Ближайший город надёжнее адреса из выгрузки: в адресах встречаются опечатки.
            "city": nearest_settlement(lat, lon, settlements) or tags.get("addr:city"),
            "opening_hours": tags.get("opening_hours"),
            "website": tags.get("website") or tags.get("contact:website"),
            "phone": tags.get("phone") or tags.get("contact:phone"),
            "wikipedia_url": wikipedia_url(wiki_title) if wiki_title else None,
            "wikidata_id": wikidata_id,
            "image_url": image,
            "popularity": popularity(tags, info),
            "bare": bare,
            "signed": signed,
        }
        if worldwide:
            place["names"] = _other_names(tags)
            place["proven"] = any(key in tags for key in _PROOF_KEYS)
        places.append(place)

    from_osm = PlaceIndex(places)
    for item in details.additions:
        info = details.entities.get(item["id"])
        description = details.intros.get(item["title"])
        about = description or (info or {}).get("description")
        candidate = {
            "name": item["name"],
            "names": item.get("names", ()),
            "category": wikidata_category(item["classes"], item["name"]),
            "lat": item["lat"],
            "lon": item["lon"],
            "wikidata_id": item["id"],
        }
        # Место из выгрузки надёжнее: оно точно есть на местности и стоит где нужно.
        if (info and item_is_gone(info)) or looks_gone(about) or from_osm.find(candidate) is not None:
            continue
        if not worldwide:
            description = about
        places.append(
            {
                "source": "wikidata",
                "osm_type": None,
                "osm_id": None,
                "name": item["name"],
                "category": candidate["category"],
                "lat": round(item["lat"], 6),
                "lon": round(item["lon"], 6),
                "description": trim_description(description) if description else None,
                "address": None,
                "city": nearest_settlement(item["lat"], item["lon"], settlements),
                "opening_hours": None,
                "website": None,
                "phone": None,
                "wikipedia_url": wikipedia_url(item["title"]),
                "wikidata_id": item["id"],
                "image_url": commons_url(info["image"]) if info and info["image"] else None,
                "popularity": popularity({}, info),
            }
        )

    # Порядок важен: из одинаковых записей остаётся более известная.
    # Среди равных впереди то, о чём есть что показать.
    places.sort(
        key=lambda p: (
            -p["popularity"],
            p["description"] is None,
            p["image_url"] is None,
            p["name"],
            p["osm_id"] or 0,
            p["wikidata_id"] or "",
        )
    )
    places = drop_duplicates(drop_junk(places, worldwide))
    for place in places:
        for key in ("bare", "signed", "names", "proven"):
            place.pop(key, None)
    _break_ties(places)
    return places


def _break_ties(places: list[dict]) -> None:
    """Делает известность у каждого места своей, не меняя порядка: равных в большом городе сотни,
    и какие из них попадут в подбор, решал бы случайный идентификатор."""
    previous = None
    for place in places:
        if previous is not None and place["popularity"] >= previous:
            place["popularity"] = round(previous - _TIE_STEP, 7)
        previous = place["popularity"]
