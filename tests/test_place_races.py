"""Место убирают из каталога в тот же миг, когда его ставят в поездку."""

import asyncio
import uuid

import pytest
from sqlalchemy import delete, select, text, update

from app.core.db import get_sessionmaker
from app.models import Place, Role, TripItem
from tests.test_sync import item_payload, now_iso, sync, trip_payload

HERE = (54.7065, 20.5120)


@pytest.fixture
async def other():
    """Чужая транзакция. Ждать дольше пары секунд ей нечего: значит, все ждут друг друга."""
    async with get_sessionmaker()() as session:
        await session.execute(text("SET LOCAL lock_timeout = '3s'"))
        yield session


async def lock(session, place_id: str) -> None:
    await session.execute(select(Place.id).where(Place.id == uuid.UUID(place_id)).with_for_update())


async def started(work) -> asyncio.Task:
    """Запускает запрос и даёт ему дойти до занятой строки."""
    task = asyncio.create_task(work)
    await asyncio.sleep(0.4)
    assert not task.done()
    return task


async def test_place_deleted_during_sync_rejects_one_item(client, make_account, make_place, other):
    account = await make_account()
    vanishing, staying = await make_place("Исчезнет", *HERE), await make_place("Останется", *HERE)
    trip = trip_payload()
    lost, kept = item_payload(trip["id"], place_id=vanishing), item_payload(trip["id"], place_id=staying)

    await lock(other, vanishing)
    await other.execute(delete(Place).where(Place.id == uuid.UUID(vanishing)))
    pushing = await started(sync(client, account, trips=[trip], items=[lost, kept]))
    await other.commit()

    result = await asyncio.wait_for(pushing, 10)
    assert result["rejected"] == [{"entity": "item", "id": lost["id"], "reason": "place_not_found"}]
    assert [i["id"] for i in result["items"]] == [kept["id"]]


async def test_place_added_to_a_trip_during_deletion_is_kept(client, make_account, make_place, other):
    account, moderator = await make_account(), await make_account(Role.moderator)
    place_id = await make_place("Музей янтаря", *HERE)
    trip = trip_payload()
    await sync(client, account, trips=[trip])

    # Пункт уже записан, но транзакция синхронизации ещё не закончилась.
    item = item_payload(trip["id"])
    other.add(
        TripItem(
            id=uuid.UUID(item["id"]),
            trip_id=uuid.UUID(trip["id"]),
            place_id=uuid.UUID(place_id),
            day_index=0,
            position=0,
            updated_at=text("now()"),
        )
    )
    await other.flush()
    removing = await started(client.delete(f"/places/{place_id}", headers=moderator.headers))
    await other.commit()
    assert (await asyncio.wait_for(removing, 10)).status_code == 204

    fresh = await sync(client, account, cursor=0)
    assert fresh["items"][0]["place_id"] == place_id
    assert fresh["places"][0]["name"] == "Музей янтаря"


async def test_waiting_sync_does_not_hold_other_places(client, make_account, make_place, other):
    """Импорт занимает места по одному в своём порядке: синхронизация не должна держать следующее."""
    account = await make_account()
    places = [await make_place(name, *HERE) for name in ("Первое", "Второе", "Третье")]
    trip = trip_payload()
    items = [item_payload(trip["id"], place_id=place_id) for place_id in places]

    await lock(other, places[1])
    pushing = await started(sync(client, account, trips=[trip], items=items))
    await lock(other, places[0])
    await lock(other, places[2])
    await other.commit()
    assert (await asyncio.wait_for(pushing, 10))["rejected"] == []


async def test_waiting_sync_does_not_hold_items(client, make_account, make_place, other):
    """Удаление места правит пункты удалённых поездок, а возвращение поездки — те же пункты."""
    account = await make_account()
    place_id = await make_place("Музей янтаря", *HERE)
    trip = trip_payload()
    item = item_payload(trip["id"], place_id=place_id)
    await sync(client, account, trips=[trip], items=[item])
    moment = now_iso(5)
    await sync(client, account, trips=[{**trip, "updated_at": moment, "deleted_at": moment}])

    await lock(other, place_id)
    restored = {**trip, "updated_at": now_iso(60)}
    another = item_payload(trip["id"], place_id=place_id)
    pushing = await started(sync(client, account, trips=[restored], items=[another]))
    await other.execute(
        update(TripItem).where(TripItem.place_id == uuid.UUID(place_id)).values(custom_title="Музей")
    )
    await other.commit()
    assert (await asyncio.wait_for(pushing, 10))["rejected"] == []
