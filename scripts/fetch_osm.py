"""Собирает каталог достопримечательностей региона из открытых источников.

Источники:
- выгрузка OpenStreetMap по региону (тот же файл, из которого строится граф дорог
  для маршрутизатора) — объекты, координаты, адреса, часы работы;
- Wikidata — число языковых разделов Википедии со статьёй об объекте (мера известности),
  главная фотография, краткое описание;
- русская Википедия — вступление статьи в качестве описания.

Результат — JSON-файл, который затем загружается в базу скриптом seed_places.py.
Файл хранится в репозитории: развернуть каталог можно без сети и без повторной сборки.

Запуск:  uv run python -m scripts.fetch_osm
"""

import argparse
import json
import math
import time
from pathlib import Path
from urllib.parse import quote

import httpx
import osmium

from app.services.geo import haversine_m

REGION_URL = "https://download.geofabrik.de/russia/kaliningrad-latest.osm.pbf"
WIKIDATA_URL = "https://www.wikidata.org/w/api.php"
WIKIPEDIA_URL = "https://ru.wikipedia.org/w/api.php"
USER_AGENT = "travel-planner-catalog-import/0.1"

BACKEND_DIR = Path(__file__).resolve().parent.parent
DEFAULT_PBF = BACKEND_DIR / "osrm-data" / "region.osm.pbf"
DEFAULT_OUTPUT = BACKEND_DIR / "data" / "places_kaliningrad.json"

# Ключи тегов, по которым объекты вообще рассматриваются.
RELEVANT_KEYS = ("tourism", "historic", "amenity", "leisure", "natural", "boundary", "man_made", "place")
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
# Одноимённые объекты ближе этого расстояния считаются дублями (точка и контур одного места).
DUPLICATE_DISTANCE_M = 150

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


def _center(points: list[tuple[float, float]]) -> tuple[float, float]:
    """Центр охватывающего прямоугольника — точка, которой объект-контур отмечается на карте."""
    lats = [lat for lat, _ in points]
    lons = [lon for _, lon in points]
    return (min(lats) + max(lats)) / 2, (min(lons) + max(lons)) / 2


def load_osm(path: Path) -> tuple[list[dict], list[dict]]:
    """Читает выгрузку и возвращает (объекты-кандидаты, населённые пункты)."""
    objects: list[dict] = []
    settlements: list[dict] = []
    processor = (
        osmium.FileProcessor(str(path))
        .with_locations()
        .with_areas()
        .with_filter(osmium.filter.KeyFilter(*RELEVANT_KEYS))
    )
    for obj in processor:
        tags = dict(obj.tags)
        if obj.is_node():
            if tags.get("place") in SETTLEMENT_REACH_M and "name" in tags:
                settlements.append(
                    {
                        "name": tags.get("name:ru") or tags["name"],
                        "lat": obj.lat,
                        "lon": obj.lon,
                        "kind": tags["place"],
                    }
                )
            osm_type, osm_id, position = "node", obj.id, (obj.lat, obj.lon)
        elif obj.is_way():
            # Замкнутые линии приходят ещё раз как площадные объекты — там и обрабатываются.
            if obj.is_closed():
                continue
            nodes = [(n.lat, n.lon) for n in obj.nodes if n.location.valid()]
            if not nodes:
                continue
            osm_type, osm_id, position = "way", obj.id, nodes[len(nodes) // 2]
        elif obj.is_area():
            points = [(n.lat, n.lon) for ring in obj.outer_rings() for n in ring if n.location.valid()]
            if not points:
                continue
            osm_type = "way" if obj.from_way() else "relation"
            osm_id, position = obj.orig_id(), _center(points)
        else:
            continue
        if is_wanted(tags) and classify(tags) is not None:
            objects.append(
                {"type": osm_type, "id": osm_id, "lat": position[0], "lon": position[1], "tags": tags}
            )
    return objects, settlements


def ensure_pbf(path: Path) -> None:
    if path.exists():
        return
    print(f"Скачивание {REGION_URL}")
    path.parent.mkdir(parents=True, exist_ok=True)
    with httpx.stream("GET", REGION_URL, follow_redirects=True, timeout=120) as response:
        response.raise_for_status()
        partial = path.with_suffix(".part")
        with partial.open("wb") as file:
            for chunk in response.iter_bytes():
                file.write(chunk)
        partial.rename(path)


def fetch_wikidata(client: httpx.Client, ids: list[str]) -> dict[str, dict]:
    """Для каждого объекта Wikidata: число разделов Википедии, фото, описание, русская статья."""
    result: dict[str, dict] = {}
    for start in range(0, len(ids), 50):
        batch = ids[start : start + 50]
        response = client.get(
            WIKIDATA_URL,
            params={
                "action": "wbgetentities",
                "ids": "|".join(batch),
                "props": "sitelinks|claims|descriptions",
                "languages": "ru",
                "format": "json",
            },
            timeout=60,
        )
        response.raise_for_status()
        for entity_id, entity in response.json().get("entities", {}).items():
            sitelinks = entity.get("sitelinks", {})
            wikipedias = [
                key for key in sitelinks if key.endswith("wiki") and key not in ("commonswiki", "specieswiki")
            ]
            image = None
            for claim in entity.get("claims", {}).get("P18", []):
                value = claim.get("mainsnak", {}).get("datavalue", {}).get("value")
                if isinstance(value, str):
                    image = value
                    break
            result[entity_id] = {
                "sitelinks": len(wikipedias),
                "image": image,
                "description": entity.get("descriptions", {}).get("ru", {}).get("value"),
                "ruwiki": sitelinks.get("ruwiki", {}).get("title"),
            }
        time.sleep(0.2)
    return result


def fetch_wikipedia_intros(client: httpx.Client, titles: list[str]) -> dict[str, str]:
    """Вступления статей русской Википедии простым текстом."""
    result: dict[str, str] = {}
    for start in range(0, len(titles), 20):
        batch = titles[start : start + 20]
        response = client.get(
            WIKIPEDIA_URL,
            params={
                "action": "query",
                "prop": "extracts",
                "exintro": 1,
                "explaintext": 1,
                "exlimit": 20,
                "redirects": 1,
                "titles": "|".join(batch),
                "format": "json",
            },
            timeout=60,
        )
        response.raise_for_status()
        query = response.json().get("query", {})
        # API возвращает нормализованные заголовки; восстанавливаем соответствие исходным.
        aliases = {
            item["to"]: item["from"] for item in query.get("normalized", []) + query.get("redirects", [])
        }
        for page in query.get("pages", {}).values():
            extract = (page.get("extract") or "").strip()
            if not extract:
                continue
            title = page["title"]
            result[title] = extract
            while title in aliases:
                title = aliases.pop(title)
                result[title] = extract
        time.sleep(0.2)
    return result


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


def popularity(tags: dict, wikidata: dict | None) -> float:
    """Известность от 0 до 1. Главный сигнал — число языковых разделов Википедии
    со статьёй об объекте: о значимых местах пишут на многих языках."""
    score = 0.15
    if tags.get("tourism") == "attraction":
        score += 0.1
    if wikidata is not None:
        score += 0.15 + 0.55 * min(1.0, math.log1p(wikidata["sitelinks"]) / math.log1p(40))
    elif tags.get("wikipedia"):
        score += 0.15
    if tags.get("website") or tags.get("contact:website"):
        score += 0.05
    return round(min(score, 1.0), 3)


def nearest_settlement(lat: float, lon: float, settlements: list[dict]) -> str | None:
    best_name, best_distance = None, float("inf")
    for settlement in settlements:
        distance = haversine_m(lat, lon, settlement["lat"], settlement["lon"])
        if distance <= SETTLEMENT_REACH_M[settlement["kind"]] and distance < best_distance:
            best_name, best_distance = settlement["name"], distance
    return best_name


def build_catalog(pbf: Path) -> list[dict]:
    ensure_pbf(pbf)
    print(f"OpenStreetMap: чтение {pbf.name}…")
    objects, settlements = load_osm(pbf)
    print(f"  объектов: {len(objects)}, населённых пунктов: {len(settlements)}")

    with httpx.Client(headers={"User-Agent": USER_AGENT}) as client:
        wikidata_ids = sorted(
            {e["tags"]["wikidata"] for e in objects if e["tags"].get("wikidata", "").startswith("Q")}
        )
        print(f"Wikidata: {len(wikidata_ids)} записей…")
        wikidata = fetch_wikidata(client, wikidata_ids)

        titles = sorted({w["ruwiki"] for w in wikidata.values() if w["ruwiki"]})
        for element in objects:
            tag = element["tags"].get("wikipedia", "")
            if tag.startswith("ru:"):
                titles.append(tag[3:])
        titles = sorted(set(titles))
        print(f"Википедия: {len(titles)} статей…")
        intros = fetch_wikipedia_intros(client, titles)

    places: list[dict] = []
    seen_wikidata: set[str] = set()
    for element in objects:
        tags = element["tags"]
        lat, lon = element["lat"], element["lon"]

        wikidata_id = tags.get("wikidata") if tags.get("wikidata", "").startswith("Q") else None
        # Один и тот же объект бывает отмечен и точкой, и контуром — оставляем первый.
        if wikidata_id:
            if wikidata_id in seen_wikidata:
                continue
            seen_wikidata.add(wikidata_id)
        info = wikidata.get(wikidata_id) if wikidata_id else None

        wiki_title = (info or {}).get("ruwiki")
        if not wiki_title and tags.get("wikipedia", "").startswith("ru:"):
            wiki_title = tags["wikipedia"][3:]
        description = intros.get(wiki_title) if wiki_title else None
        description = (
            description
            or (info or {}).get("description")
            or tags.get("description:ru")
            or tags.get("description")
        )

        image = None
        if info and info["image"]:
            image = commons_url(info["image"])
        elif tags.get("wikimedia_commons", "").startswith("File:"):
            image = commons_url(tags["wikimedia_commons"][5:])

        street, house = tags.get("addr:street"), tags.get("addr:housenumber")
        address = f"{street}, {house}" if street and house else street

        places.append(
            {
                "osm_type": element["type"],
                "osm_id": element["id"],
                "name": tags.get("name:ru") or tags["name"],
                "category": classify(tags),
                "lat": round(lat, 6),
                "lon": round(lon, 6),
                "description": trim_description(description) if description else None,
                "address": address,
                "city": tags.get("addr:city") or nearest_settlement(lat, lon, settlements),
                "opening_hours": tags.get("opening_hours"),
                "website": tags.get("website") or tags.get("contact:website"),
                "phone": tags.get("phone") or tags.get("contact:phone"),
                "wikipedia_url": f"https://ru.wikipedia.org/wiki/{quote(wiki_title.replace(' ', '_'))}"
                if wiki_title
                else None,
                "wikidata_id": wikidata_id,
                "image_url": image,
                "popularity": popularity(tags, info),
            }
        )

    places.sort(key=lambda p: (-p["popularity"], p["name"], p["osm_id"]))
    return drop_duplicates(places)


def drop_duplicates(places: list[dict]) -> list[dict]:
    """Убирает одноимённые объекты, стоящие вплотную: из пары остаётся более известный
    (список уже упорядочен по убыванию известности)."""
    kept: list[dict] = []
    by_name: dict[str, list[dict]] = {}
    for place in places:
        twins = by_name.setdefault(place["name"].casefold(), [])
        if any(
            haversine_m(place["lat"], place["lon"], twin["lat"], twin["lon"]) < DUPLICATE_DISTANCE_M
            for twin in twins
        ):
            continue
        twins.append(place)
        kept.append(place)
    return kept


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--pbf", type=Path, default=DEFAULT_PBF, help="выгрузка OpenStreetMap по региону")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args()

    places = build_catalog(args.pbf)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(places, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(f"Сохранено мест: {len(places)} → {args.output}")


if __name__ == "__main__":
    main()
