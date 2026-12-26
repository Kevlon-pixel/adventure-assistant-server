"""Собирает каталог достопримечательностей региона из открытых источников.

Источники:
- выгрузка OpenStreetMap по региону (тот же файл, из которого строится граф дорог
  для маршрутизатора) — объекты, координаты, адреса, часы работы;
- Wikidata — число языковых разделов Википедии со статьёй об объекте (мера известности),
  главная фотография, краткое описание; а ещё — список объектов региона со статьёй в
  русской Википедии: по нему места без ссылки получают её, а известные места, которых
  нет в выгрузке, добавляются в каталог;
- русская Википедия — вступление статьи в качестве описания.

Сборка общая с загрузкой города по запросу и лежит в app/services: правила чистки —
в catalog_rules.py, отбор и обогащение — в catalog_build.py.

Результат — JSON-файл, который затем загружается в базу скриптом seed_places.py.
Файл хранится в репозитории: развернуть каталог можно без сети и без повторной сборки.

Запуск:  uv run python -m scripts.fetch_osm
"""

import argparse
import asyncio
import json
from pathlib import Path

import httpx
import osmium

from app.core.config import get_settings
from app.services.catalog_build import SETTLEMENT_REACH_M, build_places, classify, fetch_details, is_wanted
from app.services.pacing import LocalPacer
from app.services.sources import Sources, box_filter, user_agent

REGION_URL = "https://download.geofabrik.de/russia/kaliningrad-latest.osm.pbf"
# Прямоугольник региона (запад, юг, восток, север) и страна в Wikidata: прямоугольник
# захватывает соседние Польшу и Литву, страна их отсекает.
REGION_BBOX = (19.55, 54.30, 22.95, 55.32)
REGION_COUNTRY = "Q159"

BACKEND_DIR = Path(__file__).resolve().parent.parent
DEFAULT_PBF = BACKEND_DIR / "osrm-data" / "region.osm.pbf"
DEFAULT_OUTPUT = BACKEND_DIR / "data" / "places_kaliningrad.json"

# Ключи тегов, по которым объекты вообще рассматриваются.
RELEVANT_KEYS = ("tourism", "historic", "amenity", "leisure", "natural", "boundary", "man_made", "place")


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


async def build_catalog(pbf: Path) -> list[dict]:
    ensure_pbf(pbf)
    print(f"OpenStreetMap: чтение {pbf.name}…")
    objects, settlements = load_osm(pbf)
    print(f"  объектов: {len(objects)}, населённых пунктов: {len(settlements)}")

    settings = get_settings()
    print("Wikidata и Википедия: сведения о местах…")
    async with httpx.AsyncClient(headers={"User-Agent": user_agent(settings)}) as http:
        sources = Sources(http, settings, LocalPacer())
        details = await fetch_details(
            sources, objects, box_filter(REGION_BBOX, REGION_COUNTRY), worldwide=False
        )
    print(
        f"  в регионе: {len(details.region)}, привязано к местам: {details.linked}, "
        f"новых мест: {len(details.additions)}, статей: {len(details.intros)}"
    )
    return build_places(objects, settlements, details)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--pbf", type=Path, default=DEFAULT_PBF, help="выгрузка OpenStreetMap по региону")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args()

    places = asyncio.run(build_catalog(args.pbf))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(places, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(f"Сохранено мест: {len(places)} → {args.output}")


if __name__ == "__main__":
    main()
