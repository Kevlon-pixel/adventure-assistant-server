import uuid
from datetime import UTC, datetime

from sqlalchemy import select

from app.core.db import get_sessionmaker
from app.models import Place, Trip, TripItem
from scripts.seed_places import sync_places


def record(osm_id: int | None, name: str, **extra) -> dict:
    base = {
        "source": "osm",
        "osm_type": "node",
        "osm_id": osm_id,
        "name": name,
        "category": "museum",
        "lat": 54.7,
        "lon": 20.5,
        "description": None,
        "address": None,
        "city": "Калининград",
        "opening_hours": None,
        "website": None,
        "phone": None,
        "wikipedia_url": None,
        "wikidata_id": None,
        "image_url": None,
        "popularity": 0.5,
    }
    return base | extra


def from_wikidata(wikidata_id: str, name: str, **extra) -> dict:
    return record(None, name, source="wikidata", osm_type=None, wikidata_id=wikidata_id, **extra)


async def run(records: list[dict]):
    async with get_sessionmaker()() as session:
        return await sync_places(session, records)


async def places_by_name() -> dict[str, Place]:
    async with get_sessionmaker()() as session:
        return {p.name: p for p in await session.scalars(select(Place))}


async def test_catalog_follows_the_file():
    report = await run([record(1, "Музей янтаря"), from_wikidata("Q100", "Кёнигсбергский собор")])
    assert (report.added, report.updated, report.removed, report.total) == (2, 0, 0, 2)
    assert {(p.name, p.source) for p in (await places_by_name()).values()} == {
        ("Музей янтаря", "osm"),
        ("Кёнигсбергский собор", "wikidata"),
    }

    # Повторная загрузка: обновление на месте, без дублей; пропавшее из файла место удаляется.
    report = await run([record(1, "Музей янтаря", description="Музей в башне Дона")])
    assert (report.added, report.updated, report.removed, report.total) == (0, 1, 1, 1)
    assert (await places_by_name())["Музей янтаря"].description == "Музей в башне Дона"


async def test_moderator_edits_survive_the_import(client, make_account):
    await run([record(1, "Музей янтаря"), from_wikidata("Q100", "Кёнигсбергский собор")])
    places = await places_by_name()
    moderator = await make_account(role="moderator")
    for name, new_name in (("Музей янтаря", "Музей янтаря в башне Дона"), ("Кёнигсбергский собор", "Собор")):
        response = await client.patch(
            f"/places/{places[name].id}", json={"name": new_name}, headers=moderator.headers
        )
        assert response.status_code == 200, response.text
    created = await client.post(
        "/places",
        json={"name": "Рыбная деревня", "category": "architecture", "lat": 54.705, "lon": 20.516},
        headers=moderator.headers,
    )
    assert created.status_code == 201, created.text

    # Файл по-прежнему называет места по-старому, а добавленного модератором в нём нет.
    report = await run([record(1, "Музей янтаря"), from_wikidata("Q100", "Кёнигсбергский собор")])
    assert (report.added, report.updated, report.kept, report.removed) == (0, 0, 2, 0)
    assert set(await places_by_name()) == {"Музей янтаря в башне Дона", "Собор", "Рыбная деревня"}

    # Правленое модератором место остаётся, даже когда из файла оно пропало.
    report = await run([])
    assert (report.removed, report.hidden, report.total) == (0, 0, 3)


async def test_place_used_in_a_trip_is_hidden_not_removed(make_account):
    await run([record(1, "Музей янтаря"), record(2, "Блошиный рынок")])
    places = await places_by_name()
    owner = await make_account()
    now = datetime.now(UTC)
    async with get_sessionmaker()() as session:
        trip = Trip(
            id=uuid.uuid4(),
            owner_id=uuid.UUID(owner.id),
            title="Калининград",
            start_date=now.date(),
            end_date=now.date(),
            updated_at=now,
        )
        session.add(trip)
        await session.flush()
        session.add(
            TripItem(
                id=uuid.uuid4(),
                trip_id=trip.id,
                place_id=places["Блошиный рынок"].id,
                day_index=0,
                position=0,
                updated_at=now,
            )
        )
        await session.commit()

    report = await run([record(1, "Музей янтаря")])
    assert (report.removed, report.hidden, report.total) == (0, 1, 2)
    assert (await places_by_name())["Блошиный рынок"].is_published is False

    # Место вернулось в файл — снова опубликовано.
    report = await run([record(1, "Музей янтаря"), record(2, "Блошиный рынок")])
    assert report.updated == 2
    assert (await places_by_name())["Блошиный рынок"].is_published is True
