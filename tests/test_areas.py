"""Запросы приложения к областям: без загрузки, она проверяется в test_area_loader.py."""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select, update

from app.core.config import get_settings
from app.core.db import get_sessionmaker
from app.models import Area, AreaHotel, Destination, Hotel

POINT = {"lat": 41.7, "lon": 44.8, "name": "Дача"}


@pytest.fixture
async def tbilisi() -> dict:
    async with get_sessionmaker()() as session:
        session.add(
            Destination(
                id=611717,
                name="Tbilisi",
                name_ru="Тбилиси",
                location="SRID=4326;POINT(44.83412 41.69143)",
                population=1_300_000,
                feature_code="PPLC",
            )
        )
        await session.commit()
    return {"destination_id": 611717}


async def change(**values) -> None:
    async with get_sessionmaker()() as session:
        await session.execute(update(Area).values(**values))
        await session.commit()


async def rows() -> list[Area]:
    async with get_sessionmaker()() as session:
        return list(await session.scalars(select(Area)))


async def test_new_area_is_queued_and_repeating_the_request_changes_nothing(client, tbilisi):
    response = await client.post("/areas", json=tbilisi)
    assert response.status_code == 202
    area = response.json()
    assert area == {
        "id": area["id"],
        "destination_id": 611717,
        "name": "Тбилиси",
        "lat": 41.69143,
        "lon": 44.83412,
        "radius_km": 15.0,
        "status": "pending",
        "stage": None,
        "places_count": 0,
        "hotels_count": 0,
        "updated_at": None,
        "retry_after_s": None,
        "error": None,
    }
    again = await client.post("/areas", json=tbilisi)
    assert (again.status_code, again.json()) == (202, area)
    assert (await client.get(f"/areas/{area['id']}")).json() == area
    # Отелей ещё нет, но список уже можно открыть.
    hotels = await client.get(f"/areas/{area['id']}/hotels")
    assert hotels.json() == {"items": [], "total": 0}


async def test_custom_point_is_one_area_for_near_coordinates_and_the_same_name(client):
    first = (await client.post("/areas", json=POINT)).json()
    assert (first["destination_id"], first["name"], first["radius_km"]) == (None, "Дача", 5)
    near = {"lat": 41.70004, "lon": 44.79996, "name": "  дача "}
    assert (await client.post("/areas", json=near)).json()["id"] == first["id"]
    # Чужое название у своей точки никто видеть не должен.
    other = (await client.post("/areas", json=POINT | {"name": "Поляна"})).json()
    assert (other["id"] != first["id"], other["name"]) == (True, "Поляна")


async def test_simultaneous_requests_create_one_area(client, tbilisi):
    responses = await asyncio.gather(*(client.post("/areas", json=tbilisi) for _ in range(10)))
    assert {r.status_code for r in responses} == {202}
    assert len({r.json()["id"] for r in responses}) == 1
    assert len(await rows()) == 1


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"destination_id": 0},
        {"destination_id": 2**31},
        {"destination_id": 1, **POINT},
        {"lat": 41.7, "lon": 44.8},
        {"lat": 41.7, "name": "Дача"},
        POINT | {"lat": 91},
        POINT | {"name": "   "},
        POINT | {"name": "a\0b"},
        POINT | {"name": "x" * 201},
    ],
)
async def test_wrong_request_is_rejected(client, body):
    response = await client.post("/areas", json=body)
    assert response.status_code == 422
    assert "detail" in response.json()
    assert await rows() == []


async def test_unknown_destination_and_area(client):
    assert (await client.post("/areas", json={"destination_id": 5})).status_code == 404
    unknown = uuid.uuid4()
    assert (await client.get(f"/areas/{unknown}")).status_code == 404
    assert (await client.get(f"/areas/{unknown}/hotels")).status_code == 404


async def test_ready_area_is_refreshed_only_when_it_is_old(client, tbilisi):
    await client.post("/areas", json=tbilisi)
    fresh = datetime.now(UTC) - timedelta(days=59)
    await change(status="ready", loaded_at=fresh, next_attempt_at=None, places_count=5)
    response = await client.post("/areas", json=tbilisi)
    assert (response.status_code, response.json()["status"]) == (200, "ready")
    assert (await rows())[0].next_attempt_at is None

    await change(loaded_at=fresh - timedelta(days=2))
    response = await client.post("/areas", json=tbilisi)
    # Поставлена на обновление, но для приложения по-прежнему готова.
    assert (response.status_code, response.json()["status"], response.json()["places_count"]) == (
        200,
        "ready",
        5,
    )
    assert (await rows())[0].next_attempt_at is not None


async def test_failed_area_gets_a_new_attempt(client, tbilisi):
    await client.post("/areas", json=tbilisi)
    await change(status="failed", error="timeout", attempts=5, next_attempt_at=None)
    area = (await rows())[0]
    shown = (await client.get(f"/areas/{area.id}")).json()
    assert (shown["status"], shown["error"], shown["retry_after_s"]) == ("failed", "timeout", None)

    response = await client.post("/areas", json=tbilisi)
    assert response.status_code == 202
    assert (response.json()["status"], response.json()["error"]) == ("pending", None)
    assert ((await rows())[0].attempts, len(await rows())) == (0, 1)


async def test_new_areas_are_limited_per_client(client, make_account, monkeypatch):
    monkeypatch.setattr(get_settings(), "area_guest_limit_per_hour", 2)
    monkeypatch.setattr(get_settings(), "area_user_limit_per_hour", 1)

    async def ask(number: int, headers: dict | None = None):
        return await client.post("/areas", json=POINT | {"name": f"Точка {number}"}, headers=headers)

    # Повтор того же запроса лимит не расходует.
    assert [(await ask(n)).status_code for n in (1, 1, 1, 2)] == [202] * 4
    refused = await ask(3)
    assert (refused.status_code, refused.headers["retry-after"]) == (429, "3600")
    assert refused.json() == {"detail": "Too many new cities requested, try again later"}
    assert (await ask(1)).status_code == 202

    # У вошедшего пользователя свой счёт.
    account = await make_account()
    assert (await ask(4, account.headers)).status_code == 202
    assert (await ask(5, account.headers)).status_code == 429


async def test_queue_has_a_common_limit(client, tbilisi, monkeypatch):
    monkeypatch.setattr(get_settings(), "area_queue_max", 1)
    await client.post("/areas", json=tbilisi)
    refused = await client.post("/areas", json=POINT)
    assert (refused.status_code, refused.headers["retry-after"]) == (503, "60")
    assert refused.json() == {"detail": "Too many cities are being loaded, try again later"}
    # Уже стоящая в очереди область по-прежнему отвечает.
    assert (await client.post("/areas", json=tbilisi)).status_code == 202

    # Устаревшей готовой области отказ не нужен: её места на месте.
    old = datetime.now(UTC) - timedelta(days=61)
    async with get_sessionmaker()() as session:
        session.add(
            Area(
                key="point:41.7,44.8:дача",
                name="Дача",
                location="SRID=4326;POINT(44.8 41.7)",
                radius_km=5,
                status="ready",
                loaded_at=old,
            )
        )
        await session.commit()
    assert (await client.post("/areas", json=POINT)).status_code == 200
    async with get_sessionmaker()() as session:
        queued = select(func.count()).select_from(Area).where(Area.next_attempt_at.is_not(None))
        assert await session.scalar(queued) == 1


async def test_area_survives_the_removal_of_its_destination(client, tbilisi):
    area = (await client.post("/areas", json=tbilisi)).json()
    async with get_sessionmaker()() as session:
        await session.delete(await session.get(Destination, 611717))
        await session.commit()
    kept = (await client.get(f"/areas/{area['id']}")).json()
    assert kept == area | {"destination_id": None}


async def test_hotels_go_from_the_center_and_unreadable_names_are_last(client):
    area = (await client.post("/areas", json=POINT)).json()
    async with get_sessionmaker()() as session:
        for number, (name, metres) in enumerate(
            [
                ("Анна", 3000),
                ("東横イン", 10),
                ("Яна", 100),
                ("Hotel Beta", 2000),
                # Точка и здание одного отеля.
                ("«Яна»", 200),
                # А это уже другой отель той же сети.
                ("Яна", 900),
                ("東横", 5),
            ]
        ):
            location = f"SRID=4326;POINT(44.8 {POINT['lat'] + metres / 111_100})"
            hotel = Hotel(name=name, kind="hotel", location=location, osm_type="node", osm_id=number)
            session.add(hotel)
            await session.flush()
            session.add(AreaHotel(area_id=uuid.UUID(area["id"]), hotel_id=hotel.id))
        await session.commit()

    async def names(**params) -> tuple[list[str], int]:
        page = (await client.get(f"/areas/{area['id']}/hotels", params=params)).json()
        return [hotel["name"] for hotel in page["items"]], page["total"]

    ordered = ["Яна", "Яна", "Hotel Beta", "Анна", "東横", "東横イン"]
    assert await names() == (ordered, 6)
    assert await names(limit=2, offset=3) == (ordered[3:5], 6)
    assert await names(q="яна") == (["Яна", "Яна"], 2)
