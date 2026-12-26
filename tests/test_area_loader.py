"""Загрузка города: настоящая база, источники подставные."""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from geoalchemy2.shape import to_shape
from sqlalchemy import select, update

from app import worker
from app.core.db import get_sessionmaker
from app.models import Area, AreaPlace, Hotel, Place, Trip, TripItem
from app.services import area_loader, areas
from app.services.catalog_import import sync_places
from tests.open_sources import MIRROR, OVERPASS, Web, osm, region_row
from tests.test_seed import record

LAT, LON = 41.69143, 44.83412
OLD = timedelta(days=61)
CASTLE = {"tourism": "attraction", "historic": "castle"}
# Заведомо прошедший срок: часы базы и приложения расходятся.
PAST = datetime(2020, 1, 1, tzinfo=UTC)


@pytest.fixture
def web() -> Web:
    return Web()


@pytest.fixture
def ask(client):
    """Просит загрузить круг радиусом 5 км вокруг точки."""

    async def request(lat: float = LAT, lon: float = LON, name: str = "Город") -> dict:
        response = await client.post("/areas", json={"lat": lat, "lon": lon, "name": name})
        assert response.status_code in (200, 202), response.text
        return response.json()

    return request


async def places(**where) -> dict[str, Place]:
    async with get_sessionmaker()() as session:
        return {p.name: p for p in await session.scalars(select(Place).filter_by(**where))}


async def area_row(area: dict) -> Area:
    async with get_sessionmaker()() as session:
        return await session.get(Area, uuid.UUID(area["id"]))


async def change(area: dict, **values) -> None:
    async with get_sessionmaker()() as session:
        await session.execute(update(Area).where(Area.id == uuid.UUID(area["id"])).values(**values))
        await session.commit()


async def load(web: Web, **settings) -> None:
    assert await web.loader(get_sessionmaker(), **settings).load_next()


async def refresh(client, web: Web, area: dict, ask, **settings) -> None:
    """Делает область устаревшей, выбирает её снова и загружает."""
    await change(area, loaded_at=datetime.now(UTC) - OLD)
    await ask(area["lat"], area["lon"], area["name"])
    await load(web, **settings)


async def put_in_trip(owner_id: str, place_id: uuid.UUID) -> None:
    now = datetime.now(UTC)
    async with get_sessionmaker()() as session:
        trip = Trip(
            id=uuid.uuid4(),
            owner_id=uuid.UUID(owner_id),
            title="Поездка",
            start_date=now.date(),
            end_date=now.date(),
            updated_at=now,
        )
        session.add(trip)
        await session.flush()
        session.add(
            TripItem(
                id=uuid.uuid4(), trip_id=trip.id, place_id=place_id, day_index=0, position=0, updated_at=now
            )
        )
        await session.commit()


# --- Настоящий ответ источников ---


async def test_real_answer_becomes_places_and_hotels(client, web, ask):
    web.load_sample()
    area = await ask()
    # Круг крупного города: образец собран по нему.
    await change(area, radius_km=15)
    await load(web)
    area = (await client.get(f"/areas/{area['id']}")).json()
    assert (area["status"], area["stage"], area["error"]) == ("ready", None, None)
    assert area["updated_at"] is not None

    found = {p["name"]: p for p in (await client.get("/places", params={"limit": 200})).json()["items"]}
    assert set(found) == {
        # Русское название из OpenStreetMap.
        "Нарикала",
        "Мать Картли",
        # Известное место, которого в ответе Overpass нет, пришло из Wikidata.
        "Сиони",
        # Русского названия нет: английское, а без него местное.
        "Museum of Illusions",
        "ონადირეს წმინდა გიორგის ეკლესია",
        # Салона OrangeTri здесь нет: ничто не говорит о его значимости.
    }
    assert area["places_count"] == len(found)
    fortress = found["Нарикала"]
    assert fortress["category"] == "castle"
    assert fortress["description"].startswith("Нарика́ла")
    assert "commons.wikimedia.org" in fortress["image_url"]
    assert fortress["wikipedia_url"].startswith("https://ru.wikipedia.org/")
    assert fortress["city"] == "Тбилиси"
    assert fortress["popularity"] > 0.8
    # Описание — только из русской Википедии, придумывать нечего.
    assert found["ონადირეს წმინდა გიორგის ეკლესია"]["description"] is None

    hotels = (await client.get(f"/areas/{area['id']}/hotels")).json()
    assert area["hotels_count"] == hotels["total"] == 2
    known, unknown = hotels["items"]
    assert (known["name"], known["kind"], known["stars"]) == ("Ambassadori", "hotel", 5)
    assert known["address"]
    assert (unknown["kind"], unknown["address"], unknown["stars"]) == ("hostel", None, None)
    assert known.keys() == {"id", "name", "kind", "lat", "lon", "address", "stars"}


async def test_hotels_stay_out_of_the_catalog(client, web, ask):
    kinds = ("hotel", "hostel", "guest_house", "apartment", "motel")
    web.elements = [osm(n, f"Приют {n}", LAT, LON + n / 1000, tourism=kind) for n, kind in enumerate(kinds)]
    # Отель в замке — тоже отель; известный отель не возвращается через Wikidata.
    web.elements.append(osm(9, "Замок", LAT, LON, tourism="hotel", historic="castle", wikidata="Q9"))
    web.region = [region_row("Q9", "Замок", LAT, LON, 40, "Q23413")]
    area = await ask()
    await load(web)
    assert await places() == {}

    page = (await client.get(f"/areas/{area['id']}/hotels", params={"limit": 2, "offset": 1})).json()
    assert ([h["name"] for h in page["items"]], page["total"]) == (["Приют 0", "Приют 1"], 6)
    page = (await client.get(f"/areas/{area['id']}/hotels", params={"q": "приют 3"})).json()
    assert [h["kind"] for h in page["items"]] == ["apartment"]
    assert (await client.get(f"/areas/{area['id']}/hotels", params={"q": "%"})).json()["total"] == 0

    around = {"lat": LAT, "lon": LON, "radius_m": 5000}
    assert (await client.get("/places", params=around)).json()["total"] == 0
    assert (await client.get("/places", params={"q": "Приют"})).json()["total"] == 0
    plan = await client.post("/recommendations/plan", json={"start": {"lat": LAT, "lon": LON}, "days": 1})
    assert [day["stops"] for day in plan.json()["days"]] == [[]]


# --- Радиус ---


async def test_radius_grows_once_when_places_are_few(client, web, ask):
    # Круг — 5 км; 0,07° широты — около 7,8 км, 0,12° — около 13 км.
    web.elements = [
        osm(1, "Рядом", LAT, LON),
        osm(2, "Подальше", LAT + 0.07, LON),
        osm(3, "Далеко", LAT + 0.12, LON),
    ]
    area = await ask()
    await load(web, area_min_places=10)
    shown = (await client.get(f"/areas/{area['id']}")).json()
    assert (shown["status"], shown["radius_km"], shown["places_count"]) == ("ready", 10, 2)
    assert set(await places()) == {"Рядом", "Подальше"}

    # При обновлении круг прежний, второй раз он не растёт.
    web.requests.clear()
    await refresh(client, web, area, ask, area_min_places=10)
    assert web.hosts.count(OVERPASS) == 1
    assert (await client.get(f"/areas/{area['id']}")).json()["radius_km"] == 10


async def test_empty_area_is_ready(client, web, ask):
    area = await ask()
    await load(web, area_min_places=10)
    shown = (await client.get(f"/areas/{area['id']}")).json()
    assert (shown["status"], shown["places_count"], shown["error"]) == ("ready", 0, None)
    assert (await client.post("/areas", json={"lat": LAT, "lon": LON, "name": "Город"})).status_code == 200


# --- Сбои ---

TIMEOUT = httpx.ReadTimeout("slow")


@pytest.mark.parametrize(
    ("fail", "error"),
    [
        ({OVERPASS: httpx.Response(504), MIRROR: httpx.Response(504)}, "timeout"),
        ({"sparql.test": httpx.Response(500)}, "source_unavailable"),
        ({"wikidata.test": httpx.Response(429)}, "rate_limited"),
        ({"wikipedia.test": TIMEOUT}, "timeout"),
    ],
)
async def test_failure_leaves_nothing_behind_and_is_retried(client, web, ask, fail, error):
    web.load_sample()
    web.fail = dict(fail)
    area = await ask()
    pauses = []
    for _ in range(3):
        await load(web)
        shown = (await client.get(f"/areas/{area['id']}")).json()
        assert (shown["status"], shown["stage"], shown["error"]) == ("pending", None, error)
        pauses.append(shown["retry_after_s"])
        assert await places() == {}
        # Раньше срока повтора нет.
        assert not await web.loader(get_sessionmaker()).load_next()
        await change(area, next_attempt_at=PAST)
    # Пауза растёт: 30, 60, 120 секунд; секунда — на расхождение часов базы и приложения.
    assert pauses[0] <= 31 < pauses[1] <= 61 < pauses[2] <= 121

    web.fail.clear()
    await load(web)
    shown = (await client.get(f"/areas/{area['id']}")).json()
    assert (shown["status"], shown["error"], shown["retry_after_s"]) == ("ready", None, None)


async def test_failure_while_saving_rolls_everything_back(client, web, ask, monkeypatch):
    web.load_sample()
    area = await ask()
    original = area_loader.save_area

    async def broken(*args) -> None:
        await original(*args)
        raise RuntimeError("connection lost")

    monkeypatch.setattr(area_loader, "save_area", broken)
    await load(web)
    assert (await client.get(f"/areas/{area['id']}")).json()["error"] == "source_unavailable"
    assert await places() == {}
    async with get_sessionmaker()() as session:
        assert list(await session.scalars(select(Hotel))) == []


async def test_attempts_are_finite_and_a_request_starts_over(client, web, ask):
    web.fail = {OVERPASS: httpx.Response(504), MIRROR: httpx.Response(504)}
    area = await ask()
    for _ in range(2):
        await change(area, next_attempt_at=PAST)
        await load(web, area_max_attempts=2)
    shown = (await client.get(f"/areas/{area['id']}")).json()
    assert (shown["status"], shown["error"], shown["retry_after_s"]) == ("failed", "timeout", None)
    assert not await web.loader(get_sessionmaker()).load_next()

    web.fail.clear()
    assert (await ask())["status"] == "pending"
    await load(web)
    assert (await client.get(f"/areas/{area['id']}")).json()["status"] == "ready"


async def test_source_that_asks_for_a_long_pause_gets_it(client, web, ask):
    limited = httpx.Response(429, headers={"Retry-After": "900"})
    web.fail = {OVERPASS: limited, MIRROR: limited}
    area = await ask()
    await load(web)
    shown = (await client.get(f"/areas/{area['id']}")).json()
    assert shown["error"] == "rate_limited"
    assert 890 <= shown["retry_after_s"] <= 901


# --- Перезапуск и несколько процессов ---


class Paused:
    """Источник, который молчит, пока его не отпустят."""

    def __init__(self, web: Web) -> None:
        self.reached, self.go = asyncio.Event(), asyncio.Event()
        self._sources = web.sources()
        self._original = self._sources.wikidata_region

    async def _wait(self, where: str) -> list[dict]:
        self.reached.set()
        await self.go.wait()
        return await self._original(where)

    async def started(self) -> None:
        """Ждёт, пока загрузка дойдёт до источника. Если её никто не начал, тест падает, а не висит."""
        async with asyncio.timeout(10):
            await self.reached.wait()

    def loader(self, web: Web) -> area_loader.AreaLoader:
        self._sources.wikidata_region = self._wait
        return area_loader.AreaLoader(get_sessionmaker(), self._sources, web.settings())


async def test_stopped_process_returns_the_area_to_the_queue(client, web, ask):
    web.load_sample()
    area = await ask()
    paused = Paused(web)
    task = asyncio.create_task(paused.loader(web).load_next())
    await paused.started()
    shown = (await client.get(f"/areas/{area['id']}")).json()
    assert (shown["status"], shown["stage"]) == ("loading", "details")
    # Пока область занята, второй раз её никто не возьмёт.
    assert not await web.loader(get_sessionmaker()).load_next()

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert (await client.get(f"/areas/{area['id']}")).json()["status"] == "pending"
    assert (await area_row(area)).attempts == 0
    await load(web)
    assert (await client.get(f"/areas/{area['id']}")).json()["status"] == "ready"


@pytest.fixture
def journal(monkeypatch, caplog):
    """Журнал процесса. Миграции в начале прогона отключают уже созданные логгеры."""
    for log in (worker.log, area_loader.log):
        monkeypatch.setattr(log, "disabled", False)
    return caplog


async def finished(task: asyncio.Task) -> bool:
    """Закончилась ли задача сама. Зависшую отменяет ещё раз, чтобы не завис и весь прогон."""
    done, _ = await asyncio.wait([task], timeout=3)
    if not done:
        task.cancel()
        await asyncio.wait([task], timeout=3)
    return bool(done)


class Outage:
    """База пропадает в миг отмены: вместо отмены приходит ошибка. Повторная отмена проходит."""

    def __init__(self) -> None:
        self.reached = asyncio.Event()
        self._happened = False

    async def wait(self) -> None:
        self.reached.set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            if self._happened:
                raise
            self._happened = True
            raise OSError("database is down") from None


@pytest.mark.parametrize("hangs", [False, True])
async def test_process_stops_even_if_the_database_is_down(web, ask, monkeypatch, journal, hangs):
    web.load_sample()
    await ask()
    paused = Paused(web)
    loader = paused.loader(web)
    task = asyncio.create_task(worker._repeat("area loading", 0.01, loader.load_waiting))
    await paused.started()

    async def down(*args, **values) -> bool:
        if hangs:
            await asyncio.sleep(60)
        raise OSError("database is down")

    monkeypatch.setattr(loader, "_update", down)
    monkeypatch.setattr(area_loader, "_RELEASE_TIMEOUT_S", 0.1)
    task.cancel()
    assert await finished(task)
    assert "release failed" in journal.text


async def test_failure_during_stop_does_not_restart_the_job(journal):
    outage = Outage()
    task = asyncio.create_task(worker._repeat("media cleanup", 0.01, outage.wait))
    await outage.reached.wait()
    task.cancel()
    assert await finished(task)
    assert "media cleanup failed" in journal.text


async def test_failed_renewal_does_not_hold_a_finished_load(web, ask, monkeypatch):
    web.load_sample()
    area = await ask()
    paused = Paused(web)
    loader = paused.loader(web)
    loader._settings = web.settings(area_lease_s=1)
    update, outage = loader._update, Outage()

    async def broken(job, **values) -> bool:
        if values.keys() != {"lease_until"}:
            return await update(job, **values)
        await outage.wait()

    monkeypatch.setattr(loader, "_update", broken)
    task = asyncio.create_task(loader.load_next())
    await paused.started()
    await outage.reached.wait()
    paused.go.set()
    assert await finished(task)
    assert (await area_row(area)).status == "ready"


async def test_vanished_process_loses_the_area_to_another(client, web, ask):
    web.load_sample()
    area = await ask()
    paused = Paused(web)
    task = asyncio.create_task(paused.loader(web).load_next())
    await paused.started()
    # Процесс перестал отзываться: аренда истекла, область берёт другой.
    await change(area, lease_until=datetime.now(UTC) - timedelta(seconds=1))
    web.elements = [osm(1, "Музей Земли", LAT, LON)]
    web.region = []
    await load(web)
    assert set(await places()) == {"Музей Земли"}
    # Очнувшийся процесс свой устаревший результат не записывает.
    paused.go.set()
    assert await task
    assert set(await places()) == {"Музей Земли"}
    assert (await client.get(f"/areas/{area['id']}")).json()["status"] == "ready"


async def test_new_area_is_taken_at_once_when_the_clock_of_the_app_is_ahead(web, ask, monkeypatch):
    class Ahead(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + timedelta(minutes=1)

    monkeypatch.setattr(areas, "datetime", Ahead)
    await ask()
    await load(web)


async def test_area_that_keeps_killing_the_process_is_given_up(client, web, ask):
    area = await ask()
    await change(area, status="loading", attempts=5, lease_until=datetime.now(UTC) - timedelta(seconds=1))
    assert not await web.loader(get_sessionmaker()).load_next()
    assert (await client.get(f"/areas/{area['id']}")).json()["status"] == "failed"


async def test_processes_share_the_common_limit(web, ask):
    for number in range(4):
        await ask(name=f"Город {number}")
    loaders = [web.loader(get_sessionmaker(), area_max_parallel=2) for _ in range(4)]
    jobs = [job for job in await asyncio.gather(*(loader.claim() for loader in loaders)) if job]
    assert len(jobs) == len({job.area_id for job in jobs}) == 2


async def test_lease_is_renewed_during_a_long_load(web, ask):
    web.load_sample()
    area = await ask()
    paused = Paused(web)
    loader = paused.loader(web)
    loader._settings = web.settings(area_lease_s=1)
    task = asyncio.create_task(loader.load_next())
    await paused.started()
    await asyncio.sleep(1.3)
    assert (await area_row(area)).lease_until > datetime.now(UTC)
    paused.go.set()
    assert await task
    assert (await area_row(area)).status == "ready"


# --- Обновление ---


async def test_refresh_follows_the_source_only_inside_the_area(client, web, ask, make_account, make_place):
    web.elements = [
        osm(1, "Музей Земли", LAT, LON),
        osm(2, "Закрытый музей", LAT + 0.001, LON),
        osm(3, "Музей из поездки", LAT + 0.002, LON),
        osm(4, "Правленый музей", LAT + 0.003, LON),
        osm(5, "Отель", LAT, LON, tourism="hotel"),
    ]
    area = await ask()
    await load(web)
    far = await ask(48.8, 2.3, "Другой город")
    web.elements.append(osm(6, "Чужой музей", 48.8, 2.3))
    await load(web)
    # Места того же круга, к которым загрузка отношения не имеет.
    await make_place("Место модератора", LAT, LON)
    before = await places()
    moderator = await make_account(role="moderator")
    edited = await client.patch(
        f"/places/{before['Правленый музей'].id}", json={"name": "Музей по-своему"}, headers=moderator.headers
    )
    assert edited.status_code == 200
    await put_in_trip(moderator.id, before["Музей из поездки"].id)

    web.elements = [osm(1, "Музей с новым именем", LAT, LON)]
    await refresh(client, web, area, ask)
    after = await places()
    assert set(after) == {
        "Музей с новым именем",
        "Музей из поездки",
        "Музей по-своему",
        "Место модератора",
        "Чужой музей",
    }
    assert after["Музей с новым именем"].id == before["Музей Земли"].id
    assert [name for name, place in after.items() if not place.is_published] == ["Музей из поездки"]
    shown = (await client.get(f"/areas/{area['id']}")).json()
    assert (shown["places_count"], shown["hotels_count"]) == (3, 0)
    assert (await client.get(f"/areas/{far['id']}")).json()["places_count"] == 1

    # Исчезнувшее место вернулось — снова опубликовано.
    web.elements.append(osm(3, "Музей из поездки", LAT + 0.002, LON))
    await refresh(client, web, area, ask)
    assert (await places())["Музей из поездки"].is_published


async def test_place_removed_by_moderator_does_not_return(client, web, ask, make_account):
    web.elements = [
        osm(1, "Музей Земли", LAT, LON),
        osm(2, "Музей из поездки", LAT + 0.002, LON),
        osm(3, "Дворец", LAT + 0.004, LON),
    ]
    area = await ask()
    await load(web)
    before = await places()
    moderator = await make_account(role="moderator")
    await put_in_trip(moderator.id, before["Музей из поездки"].id)
    for name in ("Музей Земли", "Музей из поездки"):
        response = await client.delete(f"/places/{before[name].id}", headers=moderator.headers)
        assert response.status_code == 204

    await refresh(client, web, area, ask)
    assert [p["name"] for p in (await client.get("/places")).json()["items"]] == ["Дворец"]
    assert (await client.get(f"/areas/{area['id']}")).json()["places_count"] == 1


async def test_removed_place_is_recognised_under_another_identifier(client, web, ask, make_account):
    def drawn(id: int, kind: str) -> list[dict]:
        return [
            osm(id, "Дворец Дадиани", LAT + 0.0002, LON, kind, wikidata="Q1", **CASTLE),
            osm(id + 1, "Музей Земли", LAT + 0.0102, LON, kind),
        ]

    web.elements = drawn(1, "node")
    area = await ask()
    await load(web)
    moderator = await make_account(role="moderator")
    for place in (await places()).values():
        response = await client.delete(f"/places/{place.id}", headers=moderator.headers)
        assert response.status_code == 204
    # Точки заменили контурами, а рядом с дворцом появился одноимённый музей.
    web.elements = [
        *drawn(11, "way"),
        osm(13, "Дворец Дадиани", LAT, LON, tourism="museum", wikidata="Q2"),
    ]
    for _ in range(2):
        await refresh(client, web, area, ask)
        shown = (await client.get("/places")).json()["items"]
        assert [(p["name"], p["category"]) for p in shown] == [("Дворец Дадиани", "museum")]


async def test_area_stays_available_while_it_is_refreshed(client, web, ask):
    web.load_sample()
    area = await ask()
    await load(web)
    loaded = (await client.get(f"/areas/{area['id']}")).json()
    await change(area, loaded_at=datetime.now(UTC) - OLD)
    assert (await ask())["status"] == "ready"

    paused = Paused(web)
    task = asyncio.create_task(paused.loader(web).load_next())
    await paused.started()
    during = (await client.get(f"/areas/{area['id']}")).json()
    assert (during["status"], during["stage"], during["places_count"]) == (
        "ready",
        None,
        loaded["places_count"],
    )
    paused.go.set()
    await task

    # Неудачное обновление ничего не портит и приложению не видно.
    web.fail = {OVERPASS: TIMEOUT, MIRROR: TIMEOUT}
    await refresh(client, web, area, ask)
    shown = (await client.get(f"/areas/{area['id']}")).json()
    assert (shown["status"], shown["error"], shown["retry_after_s"]) == ("ready", None, None)
    assert len(await places()) == loaded["places_count"]


async def test_city_does_not_vanish_because_of_an_empty_answer(client, web, ask):
    web.load_sample()
    area = await ask()
    await load(web)
    before = set(await places())
    web.elements, web.region = [], []
    await refresh(client, web, area, ask)
    assert set(await places()) == before
    assert (await area_row(area)).error == "source_unavailable"


# --- Пересекающиеся области ---


async def test_shared_places_are_neither_duplicated_nor_lost(client, web, ask):
    # Центры в 4,4 км, круги по 5 км: первое место видит только первая область, второе — обе.
    web.elements = [
        osm(1, "Только в первой", LAT - 0.02, LON),
        osm(2, "Общее", LAT + 0.02, LON),
        osm(3, "Общий отель", LAT + 0.02, LON, tourism="hotel"),
        osm(4, "Только во второй", LAT + 0.06, LON),
    ]
    first, second = await ask(), await ask(LAT + 0.04, LON, "Соседний город")
    await load(web)
    await load(web)
    before = await places()
    assert len(before) == 3
    async with get_sessionmaker()() as session:
        assert len(list(await session.scalars(select(AreaPlace)))) == 4
        assert len(list(await session.scalars(select(Hotel)))) == 1

    # Первой области места больше не нужны, но общее нужно второй.
    web.elements = [osm(5, "Новое", LAT - 0.02, LON), osm(4, "Только во второй", LAT + 0.06, LON)]
    await refresh(client, web, first, ask)
    assert set(await places()) == {"Общее", "Только во второй", "Новое"}
    assert (await client.get(f"/areas/{second['id']}/hotels")).json()["total"] == 1
    # Когда его не находит и вторая, оно исчезает.
    await refresh(client, web, second, ask)
    assert set(await places()) == {"Только во второй", "Новое"}
    assert (await client.get(f"/areas/{second['id']}/hotels")).json()["total"] == 0


async def test_neighbours_loaded_at_once_do_not_conflict(web, ask):
    web.elements = [osm(n, f"Музей {n}", LAT + 0.02, LON + n / 1000) for n in range(30)]
    await ask()
    await ask(LAT + 0.04, LON, "Соседний город")
    done = await asyncio.gather(*(web.loader(get_sessionmaker()).load_next() for _ in range(2)))
    assert done == [True, True]
    assert len(await places()) == 30
    async with get_sessionmaker()() as session:
        assert set(await session.scalars(select(Area.status))) == {"ready"}


async def test_same_place_under_another_identifier_is_not_duplicated(web, ask, make_place):
    # Точку заменили контуром; у модератора то же место заведено вручную.
    await make_place("Музей кукол", LAT + 0.01, LON)
    web.elements = [osm(1, "Старый музей", LAT, LON, tourism="museum", wikidata="Q1")]
    first = await ask()
    await load(web)
    id = (await places())["Старый музей"].id
    web.elements = [
        osm(7, "Новый музей", LAT + 0.0005, LON, "way", tourism="museum", wikidata="Q1"),
        osm(8, "музей «Кукол»", LAT + 0.0105, LON),
    ]
    await change(first, loaded_at=datetime.now(UTC) - OLD)
    await ask()
    await load(web)
    after = await places()
    assert set(after) == {"Новый музей", "Музей кукол"}
    assert (after["Новый музей"].id, after["Новый музей"].osm_type) == (id, "way")
    assert after["Музей кукол"].source == "manual"


# --- Пункт поездки не превращается в другое место ---


async def saved(id: uuid.UUID) -> Place:
    async with get_sessionmaker()() as session:
        return await session.get(Place, id)


async def test_neighbour_area_does_not_replace_a_place_with_its_namesake(client, web, ask, make_account):
    # Дворец видят обе области, музей в нём — только вторая: он на 90 м севернее.
    edge = LAT + 0.0445
    web.elements = [osm(1, "Лувр", edge, LON, "way", wikidata="Q1075988", **CASTLE)]
    first = await ask()
    await load(web)
    palace = (await places())["Лувр"]
    await put_in_trip((await make_account()).id, palace.id)

    web.elements.append(osm(2, "Лувр", edge + 0.0008, LON, "way", tourism="museum", wikidata="Q19675"))
    second = await ask(LAT + 0.089, LON, "Соседний город")
    await load(web)
    for area in (first, second, first):
        await refresh(client, web, area, ask)
        row = await saved(palace.id)
        assert (row.wikidata_id, row.osm_id, row.category.slug, row.is_published) == (
            *("Q1075988", 1, "castle"),
            True,
        )
        async with get_sessionmaker()() as session:
            assert set(await session.scalars(select(Place.wikidata_id))) == {"Q1075988", "Q19675"}


@pytest.mark.parametrize(("own", "other"), [("Q1", None), (None, "Q1"), (None, None)])
async def test_namesake_nearby_does_not_change_a_place_in_a_trip(client, web, ask, make_account, own, other):
    def lions(id: int, lat: float, wikidata: str | None) -> dict:
        return osm(
            id, "Львы Канта", lat, LON, tourism="attraction", **({"wikidata": wikidata} if wikidata else {})
        )

    web.elements = [lions(1, LAT, own)]
    area = await ask()
    await load(web)
    place = (await places())["Львы Канта"]
    await put_in_trip((await make_account()).id, place.id)
    web.elements = [lions(2, LAT + 0.0009, other)]
    await refresh(client, web, area, ask)
    row = await saved(place.id)
    assert (row.osm_id, row.wikidata_id, row.is_published) == (1, own, True)
    assert len(await places()) == 1


async def test_item_known_to_wikidata_gets_its_own_row_before_a_namesake(client, web, ask):
    web.elements = [osm(1, "Львы Канта", LAT, LON, tourism="attraction", wikidata="Q1")]
    area = await ask()
    await load(web)
    id = (await places())["Львы Канта"].id
    # Объект перерисован, а рядом с ним появился одноимённый без записи.
    web.elements = [
        osm(2, "Львы Канта", LAT + 0.0014, LON, tourism="attraction", website="https://example.org"),
        osm(3, "Львы Канта", LAT - 0.0004, LON, tourism="attraction", wikidata="Q1"),
    ]
    await refresh(client, web, area, ask)
    assert ((await saved(id)).osm_id, (await saved(id)).wikidata_id) == (3, "Q1")


async def test_reused_identifier_leaves_the_place_of_a_trip_alone(client, web, ask, make_account):
    web.elements = [
        osm(1, "Дворец", LAT, LON, wikidata="Q1", **CASTLE),
        osm(2, "Мельница Гейдена", LAT + 0.01, LON),
        osm(3, "Музей часов", LAT + 0.02, LON, tourism="museum", wikidata="Q3"),
    ]
    area = await ask()
    await load(web)
    before = await places()
    owner = await make_account()
    for place in before.values():
        await put_in_trip(owner.id, place.id)
    web.elements = [
        # Два объекта обменялись записями Wikidata.
        osm(3, "Дворец", LAT, LON, wikidata="Q1", **CASTLE),
        osm(1, "Музей часов", LAT + 0.02, LON, tourism="museum", wikidata="Q3"),
        # Третий теперь обозначает другое место без записи.
        osm(2, "Дом Карпова", LAT + 0.03, LON),
    ]
    await refresh(client, web, area, ask)
    after = {name: await saved(place.id) for name, place in before.items()}
    assert {name: (p.name, p.osm_id, p.is_published) for name, p in after.items()} == {
        "Дворец": ("Дворец", 3, True),
        "Мельница Гейдена": ("Мельница Гейдена", None, False),
        "Музей часов": ("Музей часов", 1, True),
    }
    assert set(await places(is_published=True)) == {"Дворец", "Музей часов", "Дом Карпова"}


CURIE, HOUSE, LIONS, PALACE, CATS = "Музей Кюри", "Дом Карпова", "Львы Канта", "Дворец Дадиани", "Музей кошек"


@pytest.mark.parametrize(
    ("before", "after", "stays"),
    [
        # Соседи в 100 м обменялись идентификаторами.
        (
            [osm(1, CURIE, LAT, LON), osm(2, HOUSE, LAT + 0.0009, LON)],
            [osm(2, CURIE, LAT, LON), osm(1, HOUSE, LAT + 0.0009, LON)],
            True,
        ),
        (
            [osm(1, CURIE, LAT, LON, tourism="museum", wikidata="Q1"), osm(2, HOUSE, LAT + 0.0009, LON)],
            [osm(2, CURIE, LAT, LON, tourism="museum", wikidata="Q1"), osm(1, HOUSE, LAT + 0.0009, LON)],
            True,
        ),
        # У соседа похожее название, прежнее место нашлось под другим идентификатором.
        (
            [osm(1, "Инстербург", LAT, LON)],
            [osm(2, "Инстербург", LAT, LON), osm(1, "Музей Инстербург", LAT + 0.0009, LON)],
            True,
        ),
        # Прежнее место узнаётся по записи Wikidata, а его идентификатор — у соседа без записи.
        (
            [osm(1, "Инстербург", LAT, LON, tourism="museum", wikidata="Q1")],
            [
                osm(2, "Инстербург", LAT, LON, tourism="museum", wikidata="Q1"),
                osm(1, "Музей Инстербург", LAT + 0.0009, LON),
            ],
            True,
        ),
        # Одну запись Wikidata дали памятникам в трёх километрах друг от друга.
        (
            [osm(1, LIONS, LAT, LON, tourism="museum", wikidata="Q1")],
            [osm(2, LIONS, LAT + 0.03, LON, tourism="museum", wikidata="Q1")],
            False,
        ),
        # Обменялись тёзки в трёх километрах.
        (
            [osm(1, LIONS, LAT, LON), osm(2, LIONS, LAT + 0.03, LON)],
            [osm(2, LIONS, LAT, LON), osm(1, LIONS, LAT + 0.03, LON)],
            True,
        ),
        # На том же месте теперь отмечено другое.
        ([osm(1, PALACE, LAT, LON, wikidata="Q1", **CASTLE)], [osm(1, CATS, LAT, LON)], False),
        ([osm(1, CATS, LAT, LON)], [osm(1, PALACE, LAT, LON, wikidata="Q1", **CASTLE)], False),
    ],
)
async def test_identifier_alone_does_not_prove_the_place(
    client, web, ask, make_account, before, after, stays
):
    web.elements = before
    area = await ask()
    await load(web)
    async with get_sessionmaker()() as session:
        old = await session.scalar(select(Place).where(Place.osm_id == 1))
    await put_in_trip((await make_account()).id, old.id)
    web.elements = after
    # Повторное обновление ничего не добавляет.
    for _ in range(2):
        await refresh(client, web, area, ask)
        row = await saved(old.id)
        assert (row.name, row.wikidata_id, row.is_published) == (old.name, old.wikidata_id, stays)
        assert to_shape(row.location).equals(to_shape(old.location))
        async with get_sessionmaker()() as session:
            shown = await session.scalars(select(Place.name).where(Place.is_published))
        assert sorted(shown) == sorted(e["tags"]["name"] for e in after)


# База отдаёт строки в порядке последней записи: проверяются оба.
@pytest.mark.parametrize("written_last", ["Q1", "Q2"])
async def test_card_kept_by_moderator_is_recognised_before_the_removed_one(
    client, web, ask, make_account, written_last
):
    web.elements = [
        osm(1, "Лувр", LAT, LON, wikidata="Q1", **CASTLE),
        osm(2, "Лувр", LAT + 0.0003, LON, tourism="museum", wikidata="Q2"),
    ]
    area = await ask()
    await load(web)
    async with get_sessionmaker()() as session:
        cards = {p.wikidata_id: p.id for p in await session.scalars(select(Place))}
    moderator = await make_account(role="moderator")
    response = await client.delete(f"/places/{cards['Q1']}", headers=moderator.headers)
    assert response.status_code == 204
    async with get_sessionmaker()() as session:
        await session.execute(update(Place).where(Place.wikidata_id == written_last).values(city="Париж"))
        await session.commit()

    # Объект перерисовали без записи Wikidata: по названию подходят обе карточки.
    web.elements = [osm(7, "Лувр", LAT, LON, "way")]
    await refresh(client, web, area, ask)
    assert [p["id"] for p in (await client.get("/places")).json()["items"]] == [str(cards["Q2"])]


async def test_refined_name_and_point_keep_the_row(client, web, ask, make_account):
    web.elements = [osm(1, "Замок Инстербург", LAT, LON, **CASTLE), osm(2, "Musée Curie", LAT + 0.01, LON)]
    area = await ask()
    await load(web)
    before = await places()
    await put_in_trip((await make_account()).id, before["Замок Инстербург"].id)
    # Место поездки уточнили, а переименованное целиком ни в чьей поездке не стоит.
    web.elements = [
        osm(1, "Инстербург", LAT + 0.0005, LON, wikidata="Q1", **CASTLE),
        osm(2, "Музей Кюри", LAT + 0.01, LON),
    ]
    await refresh(client, web, area, ask)
    after = await places()
    assert {name: p.id for name, p in after.items()} == {
        "Инстербург": before["Замок Инстербург"].id,
        "Музей Кюри": before["Musée Curie"].id,
    }
    # Запись Wikidata, пропавшая из тегов, у места поездки остаётся: по ней его и отличают.
    web.elements = [osm(1, "Инстербург", LAT + 0.0005, LON, **CASTLE)]
    await refresh(client, web, area, ask)
    assert (await saved(before["Замок Инстербург"].id)).wikidata_id == "Q1"


async def test_seed_does_not_follow_a_reused_identifier(make_account):
    near = {"lat": LAT, "lon": LON}
    next_door = {"lat": LAT + 0.0009, "lon": LON}
    await seed([record(1, CURIE, **near), record(2, HOUSE, **next_door)])
    id = (await places())[CURIE].id
    await put_in_trip((await make_account()).id, id)
    records = [record(2, CURIE, **near), record(1, HOUSE, **next_door)]
    for _ in range(2):
        await seed(records)
        assert (await saved(id)).name == CURIE
        async with get_sessionmaker()() as session:
            shown = await session.scalars(select(Place.name).where(Place.is_published))
        assert sorted(shown) == sorted([CURIE, HOUSE])


async def test_seed_does_not_replace_a_place_in_a_trip_with_its_namesake(web, ask, make_account):
    web.elements = [osm(1, "Лувр", LAT, LON, wikidata="Q1075988", **CASTLE)]
    await ask()
    await load(web)
    id = (await places())["Лувр"].id
    await put_in_trip((await make_account()).id, id)
    near = {"lat": LAT + 0.0005, "lon": LON}
    # Файл называет другой записью и сам объект, и одноимённого соседа.
    for osm_id in (2, 1):
        await seed([record(osm_id, "Лувр", wikidata_id="Q19675", **near)])
        row = await saved(id)
        assert (row.wikidata_id, row.category.slug, row.from_file) == ("Q1075988", "castle", False)


async def test_seed_gives_a_namesake_of_a_place_in_a_trip_its_own_row(web, ask, make_account):
    web.elements = [osm(1, LIONS, LAT, LON)]
    await ask()
    await load(web)
    id = (await places())[LIONS].id
    await put_in_trip((await make_account()).id, id)
    # Записи Wikidata нет ни у кого: тот же это объект или сосед, неизвестно.
    report = await seed([record(2, LIONS, lat=LAT + 0.0009, lon=LON)])
    assert (report.added, report.updated) == (1, 0)
    row = await saved(id)
    assert (row.osm_id, row.from_file, row.is_published) == (1, False, True)
    assert to_shape(row.location).y == pytest.approx(LAT)


# --- Файл каталога региона ---


async def seed(records: list[dict]):
    async with get_sessionmaker()() as session:
        return await sync_places(session, records)


async def test_seed_does_not_touch_a_loaded_city(client, web, ask):
    near = {"lat": LAT, "lon": LON}
    await seed([record(1, "Музей файла", **near), record(2, "Исчезнет", lat=LAT + 0.01, lon=LON)])
    web.elements = [
        osm(1, "Музей файла", LAT, LON),
        osm(10, "Место города", LAT + 0.002, LON),
        osm(11, "Достанется файлу", LAT + 0.003, LON),
    ]
    area = await ask()
    await load(web)
    # Местами файла распоряжается файл: загрузка города их только считает своими.
    assert set(await places(from_file=True)) == {"Музей файла", "Исчезнет"}
    assert (await client.get(f"/areas/{area['id']}")).json()["places_count"] == 4

    records = [record(1, "Музей файла", **near), record(11, "Достанется файлу", lat=LAT + 0.003, lon=LON)]
    report = await seed(records)
    assert (report.added, report.updated, report.removed, report.total) == (0, 2, 1, 3)
    assert set(await places()) == {"Музей файла", "Место города", "Достанется файлу"}

    # Из файла пропало всё: общие с городом места остаются городу.
    report = await seed([])
    assert (report.removed, report.hidden, report.total) == (0, 0, 3)
    assert await places(from_file=True) == {}
    # Теперь ими распоряжается город.
    web.elements = [osm(10, "Место города", LAT + 0.002, LON)]
    await refresh(client, web, area, ask)
    assert set(await places()) == {"Место города"}


async def test_city_refresh_does_not_remove_places_of_the_file(client, web, ask):
    await seed([record(1, "Музей файла", lat=LAT, lon=LON, description="Из файла")])
    web.elements = [osm(1, "Музей Земли", LAT, LON), osm(2, "Другой", LAT + 0.01, LON)]
    area = await ask()
    await load(web)
    assert (await places())["Музей файла"].description == "Из файла"
    web.elements = [osm(2, "Другой", LAT + 0.01, LON)]
    await refresh(client, web, area, ask)
    assert set(await places()) == {"Музей файла", "Другой"}


async def test_place_hidden_by_seed_is_published_again_by_a_city(web, ask, make_account):
    owner = await make_account()
    await seed([record(1, "Музей файла", lat=LAT, lon=LON)])
    await put_in_trip(owner.id, (await places())["Музей файла"].id)
    assert (await seed([])).hidden == 1
    # Город нашёл скрытое место снова — оно опубликовано.
    web.elements = [osm(1, "Музей Земли", LAT, LON)]
    await ask()
    await load(web)
    assert (await places())["Музей Земли"].is_published
