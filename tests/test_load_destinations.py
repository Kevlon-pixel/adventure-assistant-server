import zipfile
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select

from app.core.db import get_sessionmaker
from app.models import Destination, DestinationName
from scripts import load_destinations as loader
from scripts.load_destinations import (
    RussianName,
    pick_name,
    read_destinations,
    sync_destinations,
    tidy_region,
)


def city(id: int, name: str, code: str, country: str, region: str, population: int) -> str:
    fields = [id, name, name, "", "54.7", "20.5", "P", code, country, "", region, "", "", "", population]
    return "\t".join(map(str, [*fields, "", "1", "Europe/Kaliningrad", "2026-01-01"])) + "\n"


def alternate(
    number: int, owner: int, name: str, language: str = "ru", flags: str = "\t\t\t", until: str = ""
):
    return f"{number}\t{owner}\t{language}\t{name}\t{flags}\t\t{until}\n"


@pytest.fixture
def geonames(tmp_path: Path) -> Path:
    """Образец выгрузки GeoNames: те же файлы и столбцы, несколько строк."""
    cities = [
        city(1, "Kaliningrad", "PPLA", "RU", "23", 475_056),
        city(2, "Quiet Village", "PPL", "RU", "00", 0),
        city(3, "City District", "PPLX", "RU", "23", 90_000),
        city(4, "Ruins", "PPLQ", "RU", "23", 10),
        city(5, "Dehradun", "PPLA", "IN", "39", 522_081),
        city(6, "Yalta", "PPLA2", "UA", "11", 76_000),
        city(7, "Sevastopol", "PPLA", "UA", "20", 340_000),
        city(8, "Kinshasa", "PPLC", "CD", "06", 16_000_000),
        city(9, "London", "PPLC", "GB", "ENG", 8_961_989),
    ]
    names = [
        alternate(10, 1, "Калининград"),
        alternate(11, 1, "Кёнигсберг", flags="\t\t\t1"),
        alternate(12, 1, "Город К", until="1946"),
        alternate(13, 1, "Kaliningrad"),
        alternate(14, 1, "Königsberg", language="de"),
        alternate(15, 5, "Дехрадуне"),
        alternate(16, 5, "Дехрадун"),
        alternate(17, 100, "Калининградская Область"),
        alternate(18, 200, "Россия", flags="1\t\t\t"),
        alternate(19, 200, "Российская Федерация"),
        alternate(20, 1, "https://example.org/kaliningrad", language="link"),
        alternate(21, 1, "236000", language="post"),
        alternate(22, 1, "KGD", language="iata"),
        alternate(26, 1, "Amber City", language="en", flags="\t\t1\t"),
        alternate(23, 102, "Крым"),
        alternate(24, 203, "Заир", flags="1\t\t\t"),
        alternate(25, 203, "Демократическая Республика Конго"),
        alternate(27, 204, "Британия", flags="1\t\t\t"),
    ]
    for file, lines in (("cities500", cities), ("alternateNamesV2", names)):
        with zipfile.ZipFile(tmp_path / f"{file}.zip", "w") as archive:
            archive.writestr(f"{file}.txt", "".join(lines))
    (tmp_path / "admin1CodesASCII.txt").write_text(
        "RU.23\tKaliningrad Oblast\tKaliningrad Oblast\t100\nIN.39\tUttarakhand\tUttarakhand\t101\n"
        "UA.11\tCrimea\tCrimea\t102\nUA.20\tSevastopol City\tSevastopol City\t103\n"
    )
    country = "{}\tX\t0\tX\t{}" + "\t" * 12 + "{}\t\t\n"
    (tmp_path / "countryInfo.txt").write_text(
        "#ISO\tISO3\n"
        + country.format("RU", "Russia", 200)
        + country.format("IN", "India", 201)
        + country.format("UA", "Ukraine", 202)
        + country.format("CD", "Democratic Republic of the Congo", 203)
        + country.format("GB", "United Kingdom", 204)
    )
    return tmp_path


def test_files_are_parsed(geonames):
    records = {record["id"]: record for record in read_destinations(geonames)}
    # Район города и заброшенный пункт в справочник не попадают.
    assert records.keys() == {1, 2, 5, 6, 7, 8, 9}

    kaliningrad = records[1]
    assert kaliningrad["name"] == "Kaliningrad" and kaliningrad["name_ru"] == "Калининград"
    assert (kaliningrad["region"], kaliningrad["country"]) == ("Калининградская область", "Россия")
    assert kaliningrad["population"] == 475_056
    # Неизвестное остаётся пустым.
    village = records[2]
    assert (village["name_ru"], village["region"], village["population"]) == (None,) * 3
    assert village["names"] == {"quiet village": True}
    # Без перевода регион и страна называются как в GeoNames.
    assert (records[5]["name_ru"], records[5]["region"], records[5]["country"]) == (
        "Дехрадун",
        "Uttarakhand",
        "India",
    )


def test_all_names_become_search_keys(geonames):
    """Прежние и иноязычные названия находят город, а ссылки, индексы и коды — нет."""
    kaliningrad = next(r for r in read_destinations(geonames) if r["id"] == 1)
    assert kaliningrad["names"] == {
        "kaliningrad": True,
        "калининград": True,
        "кенигсберг": True,
        "город к": True,
        "königsberg": False,
    }


def test_countries_shown_in_a_special_way(geonames):
    records = {record["id"]: record for record in read_destinations(geonames)}
    # У Крыма и Севастополя страна не указывается, регион остаётся.
    assert [(records[i]["region"], records[i]["country_code"], records[i]["country"]) for i in (6, 7)] == [
        ("Крым", None, None),
        ("Sevastopol City", None, None),
    ]
    assert records[8]["country"] == "Демократическая Республика Конго"
    assert records[9]["country"] == "Великобритания"


def test_best_russian_name():
    def name(text: str, number: int, preferred: bool = False, short: bool = False) -> RussianName:
        return RussianName(text, number, preferred, short)

    assert pick_name([]) is None
    assert pick_name([name("Серов", 1), name("Кабаковск", 2)]) == "Серов"
    assert pick_name([name("Мбее", 1), name("Мбея", 2)], earliest=False) == "Мбея"
    assert pick_name([name("Киевом", 1), name("Киев", 2, preferred=True)]) == "Киев"
    assert pick_name([name("Питер", 1, True, True), name("Санкт-Петербург", 2, True)]) == "Санкт-Петербург"
    assert pick_name([name("Фарерские о-ва", 1, True), name("Фарерские острова", 2)]) == "Фарерские острова"


def test_yo_is_shown_when_the_main_name_confirms_it():
    def pick(latin: str, *names: str) -> str | None:
        return pick_name([RussianName(text, i, False, False) for i, text in enumerate(names)], latin=latin)

    assert pick("Plyos", "Плес", "Плёс") == "Плёс"
    assert pick("Shchëkino", "Щекино", "Щёкино") == "Щёкино"
    assert pick("Ozërsk", "Озерск", "Озёрск") == "Озёрск"
    # Второстепенное написание не подменяет привычное.
    assert pick("Pochep", "Почеп", "Почёп") == "Почеп"
    # Написания с «ё», которого в данных нет, загрузка не придумывает.
    assert pick("Orël", "Орел", "Орёл-Изумруд") == "Орел"


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("Калининградская Область", "Калининградская область"),
        ("Алтайский Край", "Алтайский край"),
        ("Зардобский Район", "Зардобский район"),
        ("Ханты-Мансийский Автономный Округ", "Ханты-Мансийский автономный округ"),
        ("Еврейская Автономная Область", "Еврейская автономная область"),
        ("Кемеровская Область-Кузбасс", "Кемеровская область — Кузбасс"),
        ("Канарские Острова", "Канарские острова"),
    ],
)
def test_region_kind_is_written_in_lower_case(source, expected):
    assert tidy_region(source) == expected


@pytest.mark.parametrize(
    "name",
    [
        "Красноярский край",
        "Республика Карелия",
        "Чеченская Республика",
        "Ханты-Мансийский автономный округ — Югра",
        "Область Валенсия",
        "Огненная Земля",
        "Новый Южный Уэльс",
        "Северная Каролина",
        "New York",
    ],
)
def test_proper_region_names_are_kept(name):
    assert tidy_region(name) == name


async def test_repeated_load_updates_the_directory(geonames, client):
    records = read_destinations(geonames)
    async with get_sessionmaker()() as session:
        first = await sync_destinations(session, records)
    assert (first.added, first.updated, first.removed) == (7, 0, 0)
    found = (await client.get("/destinations/search", params={"q": "калин"})).json()
    assert [d["name"] for d in found] == ["Калининград"]
    former = (await client.get("/destinations/search", params={"q": "Königsberg"})).json()
    assert [d["id"] for d in former] == [1]

    changed = [{**r, "population": 7} if r["id"] == 2 else r for r in records if r["id"] < 5]
    async with get_sessionmaker()() as session:
        second = await sync_destinations(session, changed)
        rows = (await session.execute(select(Destination.id, Destination.population))).all()
        named = set(await session.scalars(select(DestinationName.destination_id)))
    assert (second.added, second.updated, second.removed) == (0, 2, 5)
    assert {tuple(row) for row in rows} == {(1, 475_056), (2, 7)}
    assert named == {1, 2}

    # Пустой файл — ошибка источника, а не повод очистить справочник.
    async with get_sessionmaker()() as session:
        with pytest.raises(SystemExit):
            await sync_destinations(session, [])


def test_fresh_files_are_not_downloaded_again(geonames, monkeypatch):
    def no_network(*_, **__):
        raise httpx.ConnectError("offline")

    monkeypatch.setattr(httpx, "stream", no_network)
    loader.download(geonames, refresh=False)
    before = (geonames / "cities500.zip").read_bytes()
    with pytest.raises(httpx.ConnectError):
        loader.download(geonames, refresh=True)
    # Сбой скачивания не портит прежние файлы.
    assert (geonames / "cities500.zip").read_bytes() == before
