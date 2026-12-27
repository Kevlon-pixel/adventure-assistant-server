import pytest

from app.core import cache as cache_module
from app.core.db import get_sessionmaker
from app.models import Destination, DestinationName
from app.services.destinations import _COUNTRY_ALIASES, COUNTRY_NAMES, radius_km, search_key


@pytest.fixture
def add_destination():
    """Создаёт населённый пункт напрямую в базе."""

    async def factory(
        id: int, name: str, name_ru: str | None, lat: float, lon: float, others: tuple[str, ...] = (), **extra
    ) -> int:
        main = {search_key(text) for text in (name, name_ru, extra.pop("ascii_name", None)) if text}
        other = {search_key(text) for text in others} - main
        async with get_sessionmaker()() as session:
            session.add_all(DestinationName(key=key, destination_id=id, is_main=True) for key in main)
            session.add_all(DestinationName(key=key, destination_id=id, is_main=False) for key in other)
            session.add(
                Destination(
                    id=id,
                    name=name,
                    name_ru=name_ru,
                    location=f"SRID=4326;POINT({lon} {lat})",
                    feature_code="PPL",
                    **extra,
                )
            )
            await session.commit()
        return id

    return factory


@pytest.mark.parametrize(
    ("population", "expected"),
    [
        (None, 5),
        (1, 3),
        (5_000, 3),
        (5_001, 5),
        (50_000, 5),
        (300_000, 8),
        (1_000_000, 12),
        (1_000_001, 15),
    ],
)
def test_radius_follows_population(population, expected):
    assert radius_km(population) == expected


def test_search_key_ignores_spelling_differences():
    assert search_key("  ОРЁЛ ") == search_key("орел")
    assert search_key("Нью-Йорк") == search_key("нью  йорк")
    assert search_key("Gur’yevsk") == search_key("Gur'yevsk")


async def test_search_by_name_start(client, add_destination):
    await add_destination(1, "Orël", "Орёл", 52.97, 36.07, population=300_000, ascii_name="Orel")
    await add_destination(
        2, "São Paulo", "Сан-Паулу", -23.5, -46.6, population=12_000_000, ascii_name="Sao Paulo"
    )
    await add_destination(3, "Orelland", None, 40.0, -75.0, population=5_000)

    async def ids(q: str) -> list[int]:
        response = await client.get("/destinations/search", params={"q": q})
        assert response.status_code == 200, response.text
        return [d["id"] for d in response.json()]

    assert await ids("оРе") == await ids("орё") == [1]
    assert await ids("orel") == [1, 3]
    assert await ids("orë") == [1]
    assert await ids("сан п") == await ids("são") == await ids("sao p") == [2]
    # Только начало названия; служебные символы шаблонов ничего не значат.
    assert await ids("паулу") == await ids("%") == await ids("o_el") == await ids("a\0") == []


async def test_search_puts_large_cities_first_and_tells_namesakes_apart(client, add_destination):
    belarus = {"region": "Гомельская область", "country_code": "BY", "country": "Беларусь"}
    russia = {"region": "Калининградская область", "country_code": "RU", "country": "Россия"}
    await add_destination(1, "Svetlogorsk", "Светлогорск", 54.94, 20.15, population=11_000, **russia)
    await add_destination(2, "Svetlogorsk", "Светлогорск", 52.63, 29.74, population=61_000, **belarus)
    await add_destination(3, "Svetlogorsk", "Светлогорск", 66.9, 88.3)

    found = (await client.get("/destinations/search", params={"q": "светлогорск"})).json()
    assert [(d["id"], d["country_code"], d["region"]) for d in found] == [
        (2, "BY", "Гомельская область"),
        (1, "RU", "Калининградская область"),
        (3, None, None),
    ]
    assert found[2]["population"] is None


async def test_small_town_is_found_by_its_full_name(client, add_destination):
    await add_destination(1, "Mir", "Мир", 53.45, 26.46, population=2_000)
    for index in range(4):
        await add_destination(10 + index, "Mirny", "Мирный", 60, 30 + index, population=100_000 - index)

    found = (await client.get("/destinations/search", params={"q": "мир", "limit": 3})).json()
    assert [d["id"] for d in found] == [10, 11, 1]
    # Когда место в выдаче одно, оно достаётся полному совпадению.
    only = (await client.get("/destinations/search", params={"q": "мир", "limit": 1})).json()
    assert [d["id"] for d in only] == [1]


@pytest.mark.parametrize(("stored", "other"), [("Плес", "Плёс"), ("Орёл", "Орел"), ("Королёв", "Королев")])
async def test_exact_name_comes_first_with_either_e(client, add_destination, stored, other):
    await add_destination(1, "Exact", stored, 57.46, 41.51, population=2_000)
    await add_destination(2, "Similar", f"{other}ант", 40.0, -111.0, population=900_000)
    await add_destination(3, "Namesake", other, 50.0, 40.0, population=30_000)

    for q in (stored, other, other.upper()):
        found = (await client.get("/destinations/search", params={"q": q})).json()
        assert [d["id"] for d in found] == [3, 1, 2]


async def test_short_query_shows_large_cities_and_keeps_the_exact_name_visible(client, add_destination):
    await add_destination(1, "Moscow", "Москва", 55.75, 37.62, population=10_000_000)
    await add_destination(2, "Mos", "Мос", 42.2, -8.6, population=14_000)
    await add_destination(3, "Berlin", "Берлин", 52.5, 13.4, population=3_400_000)
    await add_destination(4, "Berre", "Бер", 43.5, 5.2, population=1_400)
    await add_destination(5, "Paris", "Париж", 48.85, 2.35, population=2_100_000)
    await add_destination(6, "Par", None, 50.35, -4.7, population=9_000)
    await add_destination(7, "Mir", "Мир", 53.45, 26.46, population=2_000)
    await add_destination(8, "Ufa", "Уфа", 54.74, 55.97, population=1_100_000)
    await add_destination(9, "Rome", "Рим", 41.9, 12.5, population=2_300_000)
    await add_destination(10, "Rimini", "Римини", 44.06, 12.57, population=148_000)
    for index in range(12):
        await add_destination(100 + index, "Mirny", "Мирный", 60, 30 + index, population=100_000 - index)

    async def ids(q: str) -> list[int]:
        return [d["id"] for d in (await client.get("/destinations/search", params={"q": q})).json()]

    assert await ids("мос") == [1, 2]
    assert await ids("бер") == [3, 4]
    assert await ids("par") == [5, 6]
    assert await ids("рим") == [9, 10]
    assert await ids("уфа") == [8]
    # Мельче всех, но виден: пятая строка из десяти.
    assert await ids("мир") == [100, 101, 102, 103, 7, 104, 105, 106, 107, 108]


async def test_search_knows_foreign_and_former_names(client, add_destination):
    await add_destination(1, "Cologne", "Кёльн", 50.94, 6.96, others=("Köln",), population=1_000_000)
    await add_destination(2, "Almaty", "Алматы", 43.25, 76.92, others=("Алма-Ата",), population=2_000_000)
    await add_destination(3, "Paris", "Париж", 48.85, 2.35, population=2_100_000)
    await add_destination(4, "Parma", "Парма", 44.8, 10.33, population=200_000)
    await add_destination(
        5, "Warsaw", "Варшава", 52.2, 21.0, others=("Paris of the North",), population=3_000_000
    )

    async def ids(q: str, limit: int = 10) -> list[int]:
        params = {"q": q, "limit": limit}
        return [d["id"] for d in (await client.get("/destinations/search", params=params)).json()]

    assert await ids("köln") == await ids("köl") == [1]
    assert await ids("алма ата") == await ids("Алма-А") == [2]
    # Другие названия занимают только места, оставшиеся после основных.
    assert await ids("par", limit=2) == [3, 4]
    assert await ids("par", limit=3) == [5, 3, 4]


async def test_search_within_a_country(client, add_destination):
    japan = {"country_code": "JP", "country": "Япония"}
    russia = {"country_code": "RU", "country": "Россия"}
    await add_destination(1, "Tokyo", "Токио", 35.69, 139.69, population=9_700_000, **japan)
    await add_destination(2, "Tokushima", "Токусима", 34.07, 134.56, population=250_000, **japan)
    await add_destination(3, "Toksovo", "Токсово", 60.15, 30.52, population=6_000, **russia)
    await add_destination(4, "Sevastopol", "Севастополь", 44.6, 33.52, population=547_000)

    async def ids(q: str, **params) -> list[int]:
        response = await client.get("/destinations/search", params={"q": q, **params})
        assert response.status_code == 200, response.text
        return [d["id"] for d in response.json()]

    # Одинаковые запросы идут подряд: ответ одной страны не должен достаться другой из кэша.
    assert await ids("ток") == [1, 2, 3]
    assert await ids("ток", country="JP") == await ids("ток", country="jp") == [1, 2]
    assert await ids("ток", country="Ru") == [3]
    assert await ids("ток", country="JP", limit=1) == [1]
    assert await ids("токсово", country="JP") == await ids("ток", country="ZZ") == []
    # Страна у Севастополя не указана: он находится только без неё.
    assert await ids("сев") == [4]
    assert await ids("сев", country="RU") == await ids("сев", country="UA") == []


@pytest.mark.parametrize("country", ["", "J", "JPN", "J1", "ЯП", "JP\n", "%%"])
async def test_search_refuses_a_malformed_country(client, country):
    response = await client.get("/destinations/search", params={"q": "ток", "country": country})
    assert response.status_code == 422


async def test_countries(client, add_destination):
    assert (await client.get("/destinations/countries")).json() == []
    await cache_module.close_cache()

    japan = {"country_code": "JP", "country": "Япония"}
    await add_destination(1, "Osaka", "Осака", 34.69, 135.5, population=2_700_000, **japan)
    await add_destination(2, "Tokyo", "Токио", 35.69, 139.69, population=9_700_000, **japan)
    await add_destination(3, "Hamlet", None, 36.0, 140.0, **japan)
    await add_destination(4, "Shire", None, 1.5, 2.5, country_code="AA", country="Ямайка")
    await add_destination(5, "Minsk", "Минск", 53.9, 27.57, country_code="BY", country="Беларусь")
    await add_destination(6, "Sevastopol", "Севастополь", 44.6, 33.52, population=547_000)

    expected = [
        {
            "code": "BY",
            "name": "Беларусь",
            "aliases": ["Belarus", "Республика Беларусь", "Белоруссия"],
            "lat": 53.9,
            "lon": 27.57,
        },
        {"code": "AA", "name": "Ямайка", "aliases": [], "lat": 1.5, "lon": 2.5},
        {"code": "JP", "name": "Япония", "aliases": ["Japan", "Nippon"], "lat": 35.69, "lon": 139.69},
    ]
    response = await client.get("/destinations/countries")
    assert response.status_code == 200
    assert response.json() == expected

    # Ответ запоминается, как и поиск, и меняется после загрузки справочника.
    await add_destination(7, "Yokohama", None, 35.4, 139.6, population=99_000_000, **japan)
    assert (await client.get("/destinations/countries")).json() == expected
    await cache_module.invalidate_catalog()
    assert (await client.get("/destinations/countries")).json()[-1]["lat"] == 35.4


async def test_familiar_country_names_do_not_need_a_reload(client, add_destination):
    """В загруженном раньше справочнике названия из GeoNames, а показываются привычные."""
    await add_destination(1, "London", "Лондон", 51.5, -0.13, country_code="GB", country="Британия")
    await add_destination(2, "Seoul", "Сеул", 37.57, 126.98, country_code="KR", country="Республика Корея")
    await add_destination(3, "Sevastopol", "Севастополь", 44.6, 33.52)

    listed = {c["code"]: c for c in (await client.get("/destinations/countries")).json()}
    assert {code: country["name"] for code, country in listed.items()} == {
        "GB": "Великобритания",
        "KR": "Южная Корея",
    }
    assert {"United Kingdom", "Англия", "Британия"} <= set(listed["GB"]["aliases"])
    assert {"South Korea", "Корея", "Республика Корея"} <= set(listed["KR"]["aliases"])

    found = (await client.get("/destinations/search", params={"q": "лондон"})).json()
    assert found[0]["country"] == "Великобритания"
    assert (await resolve(client, 51.5, -0.13)).json()["country"] == "Великобритания"
    assert (await client.get("/destinations/2")).json()["country"] == "Южная Корея"
    assert (await resolve(client, 44.6, 33.52)).json()["country"] is None


async def test_answers_with_the_former_names_are_not_used(client, add_destination):
    await add_destination(1, "London", "Лондон", 51.5, -0.13, country_code="GB", country="Британия")
    for suffix in ("countries", "10:лондон"):
        await cache_module.get_cache().set_json(f"catalog:v0:destinations:{suffix}", [], 100)
    assert len((await client.get("/destinations/countries")).json()) == 1
    assert len((await client.get("/destinations/search", params={"q": "лондон"})).json()) == 1


def test_country_aliases_are_clean():
    assert COUNTRY_NAMES.keys() <= _COUNTRY_ALIASES.keys()
    for code, aliases in _COUNTRY_ALIASES.items():
        assert all(alias and alias == alias.strip() for alias in aliases), code
        assert len(set(aliases)) == len(aliases), code
        assert COUNTRY_NAMES.get(code) not in aliases, code


async def test_get_destination(client, add_destination):
    await add_destination(
        611717,
        "Tbilisi",
        "Тбилиси",
        41.69143,
        44.83412,
        population=1_331_485,
        region="Тбилиси",
        country_code="GE",
        country="Грузия",
    )
    assert (await client.get("/destinations/611717")).json() == {
        "id": 611717,
        "name": "Тбилиси",
        "region": "Тбилиси",
        "country_code": "GE",
        "country": "Грузия",
        "lat": 41.69143,
        "lon": 44.83412,
        "population": 1_331_485,
        "radius_km": 15.0,
    }
    assert (await client.get("/destinations/1")).status_code == 404


async def resolve(client, lat: float, lon: float, name: str | None = None):
    params = {"lat": lat, "lon": lon} | ({"name": name} if name is not None else {})
    return await client.get("/destinations/resolve", params=params)


async def test_resolve_prefers_label_then_cover_then_distance(client, add_destination):
    # Один градус широты — около 111 км.
    city = await add_destination(1, "City", "Город", 50.0, 30.0, population=2_000_000)
    village = await add_destination(2, "Village", "Село", 50.15, 30.0, population=500)

    # 11 км от города и 5,6 км от села: точка внутри радиуса города, но не села.
    assert (await resolve(client, 50.1, 30.0)).json()["id"] == city
    # Подпись с карты важнее расстояния.
    assert (await resolve(client, 50.1, 30.0, "СЕЛО")).json()["id"] == village
    # Незнакомая подпись не мешает подбору по расстоянию.
    assert (await resolve(client, 50.151, 30.0, "Парк")).json()["id"] == village
    # Точку не накрывает никто — берётся ближайший.
    assert (await resolve(client, 50.3, 30.0)).json()["id"] == village


async def test_resolve_understands_labels_in_any_language(client, add_destination):
    region = {"region": "Токио", "country_code": "JP"}
    tokyo = await add_destination(
        1, "Tokyo", "Токио", 35.69, 139.69, others=("東京都", "東京"), population=9_700_000, **region
    )
    ward = await add_destination(
        2, "Chuo", "Чуо", 35.67, 139.77, others=("中央区",), population=169_000, **region
    )

    assert (await resolve(client, 35.671, 139.768, "東京都")).json()["id"] == tokyo
    assert (await resolve(client, 35.671, 139.768, "中央区")).json()["id"] == ward
    # Основное название вернее совпадения на другом языке, даже если его носитель дальше.
    twin = await add_destination(3, "Edo", None, 35.67, 139.768, others=("Токио",), population=500, **region)
    assert (await resolve(client, 35.671, 139.768, "Токио")).json()["id"] == tokyo
    assert (await resolve(client, 35.671, 139.768, "Edo")).json()["id"] == twin


async def test_unknown_label_prefers_the_city_over_its_district(client, add_destination):
    cairo = {"region": "Каир", "country_code": "EG"}
    city = await add_destination(1, "Cairo", None, 30.0, 31.0, population=9_600_000, **cairo)
    await add_destination(2, "District", None, 30.05, 31.0, population=100_000, **cairo)
    # Те же места и размеры, но самостоятельность видна по населению, региону или стране.
    twin = await add_destination(3, "Twin", None, 29.95, 31.0, population=4_300_000, **cairo)
    other = await add_destination(
        4, "Other Region", None, 30.0, 31.06, population=100_000, region="Гиза", country_code="EG"
    )
    abroad = await add_destination(
        5, "Abroad", None, 30.0, 30.94, population=100_000, region="Каир", country_code="LY"
    )

    async def found(lat: float, lon: float, name: str | None = "Кафе") -> int:
        return (await resolve(client, lat, lon, name)).json()["id"]

    assert await found(30.05, 31.0) == city
    assert await found(30.05, 31.0, "District") == 2
    # Без подписи, как и прежде, выбирается ближайший.
    assert await found(30.05, 31.0, None) == 2
    assert await found(29.95, 31.0) == twin
    assert await found(30.0, 31.06) == other
    assert await found(30.0, 30.94) == abroad


@pytest.mark.parametrize("name", ["\0", " \0\t\x1f "])
async def test_control_characters_are_not_a_label(client, name):
    assert (await resolve(client, 0, -140, name)).status_code == 404
    assert (await resolve(client, 0, -140, f"Немо{name}")).json()["name"] == "Немо"


async def test_resolve_far_from_everything(client, add_destination):
    await add_destination(1, "City", "Город", 50.0, 30.0, population=2_000_000)

    assert (await resolve(client, 50.5, 30.0)).status_code == 404
    assert (await resolve(client, 50.5, 30.0, "  ")).status_code == 404
    assert (await resolve(client, 50.5, 30.0, " Дальний хутор ")).json() == {
        "id": None,
        "name": "Дальний хутор",
        "region": None,
        "country_code": None,
        "country": None,
        "lat": 50.5,
        "lon": 30.0,
        "population": None,
        "radius_km": 5.0,
    }


async def test_resolve_crosses_the_antimeridian(client, add_destination):
    await add_destination(1, "West", None, -16.8, 179.95, population=3_000)
    await add_destination(2, "East", None, 60.0, -179.95, population=3_000)

    assert (await resolve(client, -16.8, -179.95)).json()["id"] == 1
    assert (await resolve(client, 60.0, 179.95)).json()["id"] == 2


async def test_destinations_work_before_the_directory_is_loaded(client):
    assert (await client.get("/destinations/search", params={"q": "Москва"})).json() == []
    assert (await resolve(client, 55.75, 37.62)).status_code == 404
    assert (await resolve(client, 55.75, 37.62, "Москва")).json()["id"] is None


@pytest.mark.parametrize(
    "path",
    [
        "search",
        "search?q=",
        "search?q=a&limit=0",
        "search?q=a&limit=21",
        "resolve?lat=1",
        "resolve?lat=91&lon=0",
        "resolve?lat=0&lon=180.1",
        "resolve?lat=nan&lon=0",
        "0",
        "2147483648",
    ],
)
async def test_parameters_are_validated(client, path):
    assert (await client.get(f"/destinations/{path}")).status_code == 422
