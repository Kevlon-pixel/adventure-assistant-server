"""Сборка мест города из ответов источников."""

import pytest

from app.services.catalog_build import Details, build_places, is_wanted_worldwide, popularity

LAT, LON = 48.86, 2.33

# Свойства Wikidata: координаты, население, главный офис, число учащихся.
PLACE, POPULATION, OFFICE, STUDENTS = "P625", "P1082", "P159", "P2196"
MUSEUM, CASTLE, THEATRE, UNIVERSITY = "Q33506", "Q751876", "Q24354", "Q875538"
SHOP = "Q216107"
DESTROYED, DESTROYED_BUILDING = "Q56556915", "Q19860854"


def entity(links: int, *classes: str, properties=(PLACE,), states=()) -> dict:
    return {
        "sitelinks": links,
        "image": None,
        "description": None,
        "label": None,
        "ruwiki": None,
        "classes": set(classes),
        "states": set(states),
        "properties": set(properties),
    }


def osm(id: int, name: str, lat: float = LAT, **tags) -> dict:
    return {"type": "node", "id": id, "lat": lat, "lon": LON, "tags": {"name": name, **tags}}


def addition(id: str, name: str, *classes: str) -> dict:
    return {"id": id, "title": name, "name": name, "lat": LAT, "lon": LON, "classes": set(classes)}


def build(
    objects: list[dict], entities: dict | None = None, additions: list[dict] | None = None
) -> list[dict]:
    objects = [o for o in objects if is_wanted_worldwide(o["tags"])]
    details = Details({}, 0, additions or [], entities or {}, {})
    return build_places(objects, [], details, worldwide=True)


def test_palace_and_museum_of_the_same_name_are_two_places():
    palace = osm(1, "Лувр", tourism="attraction", historic="castle", wikidata="Q1075988")
    museum = osm(2, "Лувр", LAT + 0.0005, tourism="museum", wikidata="Q19675")
    places = build([palace, museum], {"Q1075988": entity(39, CASTLE), "Q19675": entity(159, MUSEUM)})
    assert [(p["name"], p["category"], p["wikidata_id"]) for p in places] == [
        ("Лувр", "museum", "Q19675"),
        ("Лувр", "castle", "Q1075988"),
    ]
    # Известное место, которого нет в OpenStreetMap, одноимённый сосед тоже не заслоняет.
    places = build([palace], {}, [addition("Q19675", "Лувр", MUSEUM)])
    assert {p["wikidata_id"] for p in places} == {"Q1075988", "Q19675"}


ATTRACTION = {"tourism": "attraction"}


def test_popularity_tells_world_famous_places_apart():
    scores = [popularity(ATTRACTION, entity(links)) for links in (0, 3, 12, 40, 41, 60, 120, 193, 400)]
    assert scores == sorted(set(scores))
    assert scores[0] >= 0 and scores[-1] < 1
    # Музею не нужна вторая отметка, чтобы стоять наравне с достопримечательностью.
    assert popularity({"tourism": "museum"}, entity(60)) == popularity(ATTRACTION, entity(60))


@pytest.mark.parametrize(
    "article",
    [
        # Университет известен сам, а не его здание.
        entity(80, UNIVERSITY, properties=(PLACE, OFFICE, STUDENTS)),
        # Бастилия знаменита, а на карте отмечены её камни.
        entity(80, CASTLE, DESTROYED_BUILDING),
        # Статья о единице длины, а не об эталоне на стене.
        entity(180, properties=()),
        # Статья о городке, в музее которого поставили эту ссылку.
        entity(57, properties=(PLACE, POPULATION)),
    ],
)
def test_fame_of_something_else_does_not_count(article):
    assert popularity(ATTRACTION, article) < popularity(ATTRACTION, entity(20, CASTLE))


def test_only_an_institution_loses_the_fame_of_its_article():
    famous = popularity(ATTRACTION, entity(60))
    # К театру, универмагу и катерам приходят ради них самих, хотя они тоже организации.
    for kind in (THEATRE, SHOP):
        assert popularity(ATTRACTION, entity(60, kind, properties=(PLACE, OFFICE))) == famous
    parliament = entity(60, properties=(PLACE, OFFICE))
    assert popularity(ATTRACTION | {"government": "legislative"}, parliament) < famous - 0.1


def test_equal_places_have_a_constant_order():
    objects = [osm(n, f"Дом {letter}", LAT + n / 100, **ATTRACTION) for n, letter in enumerate("вбгад")]
    places = build(objects)
    assert [p["name"] for p in places] == ["Дом а", "Дом б", "Дом в", "Дом г", "Дом д"]
    assert len({p["popularity"] for p in places}) == 5
    assert places == build(objects[::-1])


def test_gallery_needs_a_sign_of_significance():
    places = build(
        [
            osm(1, "Galerie Perrotin", tourism="gallery", website="https://example.org"),
            osm(2, "Galerie Vivienne", LAT + 0.01, tourism="gallery", wikidata="Q1"),
            osm(3, "La Ville des Arts", LAT + 0.02, tourism="gallery", historic="manor"),
            osm(4, "Musée Zadkine", LAT + 0.03, tourism="gallery"),
            osm(5, "Fondation Custodia", LAT + 0.04, tourism="museum"),
        ]
    )
    assert {p["osm_id"] for p in places} == {2, 3, 4, 5}


def test_vanished_place_is_taken_only_from_the_map():
    gone = entity(20, CASTLE, states=(DESTROYED,))
    assert build([], {"Q5": gone}, [addition("Q5", "Старый замок", CASTLE)]) == []
    # На карте оно есть: руины или ворота, которые Wikidata зря считает снесёнными.
    assert len(build([osm(1, "Старый замок", historic="castle", wikidata="Q5")], {"Q5": gone})) == 1


def test_razed_object_is_dropped():
    assert build([osm(1, "Château d'Issy", historic="castle", razed="yes")]) == []
    assert len(build([osm(1, "Château d'Issy", historic="castle", razed="no")])) == 1


@pytest.mark.parametrize(
    "proof",
    [
        {"website": "https://example.org"},
        {"opening_hours": "Mo-Su 10:00-18:00"},
        {"description": "Zámek z roku 1599"},
        {"addr:street": "Zámecká"},
        {"heritage": "2"},
        {"start_date": "1599"},
    ],
)
def test_one_common_word_is_a_name_when_something_is_known(proof):
    assert build([osm(1, "Zámek", historic="castle")]) == []
    [castle] = build([osm(1, "Zámek", historic="castle", **proof)])
    assert "proven" not in castle
