"""Места и отели города из открытых источников. О базе здесь ничего не известно."""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from app.core.types import AreaStage
from app.services.catalog_build import (
    HISTORIC_VALUES,
    HOTEL_KINDS,
    SETTLEMENT_REACH_M,
    TOURISM_VALUES,
    build_hotels,
    build_places,
    classify,
    fetch_details,
    is_hotel,
    is_wanted_worldwide,
    wikidata_tag,
)
from app.services.catalog_rules import local_name
from app.services.geo import haversine_m
from app.services.sources import Sources, circle_filter

# Порядок объектов — как в выгрузке OpenStreetMap: из точки и контура одного места остаётся точка.
_TYPE_ORDER = {"node": 0, "way": 1, "relation": 2}


@dataclass(frozen=True)
class CityCatalog:
    places: list[dict]
    hotels: list[dict]
    # Сколько объектов вообще прислал OpenStreetMap.
    elements_count: int


def _one_of(values) -> str:
    return "|".join(sorted(values))


def overpass_query(lat: float, lon: float, radius_km: float) -> str:
    """Объекты, из которых `is_wanted_worldwide` отбирает места, отели и ближайшие города."""
    circle = f"(around:{radius_km * 1000:.0f},{lat},{lon})"
    settlements = f"(around:{radius_km * 1000 + max(SETTLEMENT_REACH_M.values()):.0f},{lat},{lon})"
    selectors = [
        f'nwr{circle}["tourism"~"^({_one_of(TOURISM_VALUES | HOTEL_KINDS)})$"]["name"]',
        f'nwr{circle}["historic"~"^({_one_of(HISTORIC_VALUES)})$"]["name"]',
        f'nwr{circle}["natural"="beach"]["name"]',
        f'nwr{circle}["boundary"="national_park"]["name"]',
        f'nwr{circle}["man_made"="lighthouse"]["name"]',
        f'nwr{circle}["historic"="memorial"]["name"]["wikidata"]',
        f'nwr{circle}["tourism"="artwork"]["name"]["wikidata"]',
        f'nwr{circle}["amenity"="place_of_worship"]["name"]["wikidata"]',
        f'nwr{circle}["leisure"~"^(park|garden|nature_reserve)$"]["name"]["wikidata"]',
        f'node{settlements}["place"~"^({_one_of(SETTLEMENT_REACH_M)})$"]["name"]',
    ]
    return f"({';'.join(selectors)};);out tags center;"


def _positioned(elements: list[dict]) -> list[dict]:
    """Объекты с координатами; у контуров это центр охватывающего прямоугольника."""
    result = []
    for element in elements:
        point = element if element["type"] == "node" else element.get("center")
        # У отношения без геометрии центра нет.
        if point and "lat" in point and element.get("tags"):
            result.append(
                {
                    "type": element["type"],
                    "id": element["id"],
                    "lat": point["lat"],
                    "lon": point["lon"],
                    "tags": element["tags"],
                }
            )
    return sorted(result, key=lambda e: (_TYPE_ORDER[e["type"]], e["id"]))


async def collect_city(
    sources: Sources,
    lat: float,
    lon: float,
    radius_km: float,
    on_stage: Callable[[AreaStage], Awaitable[None]],
) -> CityCatalog:
    """Собирает места и отели, центр которых лежит в круге."""
    await on_stage(AreaStage.places)
    elements = _positioned(await sources.overpass(overpass_query(lat, lon, radius_km)))
    settlements = [
        {
            "name": e["tags"].get("name:ru") or local_name(e["tags"]),
            "lat": e["lat"],
            "lon": e["lon"],
            "kind": e["tags"]["place"],
        }
        for e in elements
        if e["type"] == "node" and e["tags"].get("place") in SETTLEMENT_REACH_M
    ]
    # Overpass присылает и то, что круг лишь задело: центр большого парка бывает далеко за ним.
    inside = [e for e in elements if haversine_m(lat, lon, e["lat"], e["lon"]) <= radius_km * 1000]
    objects = [e for e in inside if is_wanted_worldwide(e["tags"]) and classify(e["tags"])]
    hotels = [e for e in inside if is_hotel(e["tags"])]

    await on_stage(AreaStage.details)
    taken = frozenset(filter(None, (wikidata_tag(e["tags"]) for e in hotels)))
    where = circle_filter(lat, lon, radius_km)
    details = await fetch_details(sources, objects, where, worldwide=True, taken=taken)
    # Счёт в большом городе занимает секунды: в отдельном потоке он не мешает остальным задачам.
    places = await asyncio.to_thread(build_places, objects, settlements, details, True)
    return CityCatalog(places, await asyncio.to_thread(build_hotels, hotels), len(elements))
