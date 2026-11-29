import uuid
from datetime import UTC, datetime, timedelta


def now_iso(offset_s: int = 0) -> str:
    return (datetime.now(UTC) + timedelta(seconds=offset_s)).isoformat()


def trip_payload(trip_id: str | None = None, **overrides) -> dict:
    return {
        "id": trip_id or str(uuid.uuid4()),
        "title": "Выходные в Калининграде",
        "start_date": "2027-05-01",
        "end_date": "2027-05-03",
        "updated_at": now_iso(),
        **overrides,
    }


def item_payload(trip_id: str, **overrides) -> dict:
    return {
        "id": str(uuid.uuid4()),
        "trip_id": trip_id,
        "day_index": 0,
        "position": 0,
        "updated_at": now_iso(),
        **overrides,
    }


def note_payload(trip_id: str, **overrides) -> dict:
    return {
        "id": str(uuid.uuid4()),
        "trip_id": trip_id,
        "text": "Купить билеты заранее",
        "created_at": now_iso(),
        "updated_at": now_iso(),
        **overrides,
    }


async def sync(client, account, **body) -> dict:
    response = await client.post("/sync", json=body, headers=account.headers)
    assert response.status_code == 200, response.text
    return response.json()


async def test_push_then_pull_on_another_device(client, make_account, make_place):
    account = await make_account()
    place_id = await make_place("Музей янтаря", 54.7220, 20.5226)
    trip = trip_payload()
    item = item_payload(trip["id"], place_id=place_id, start_time="10:30:00", duration_min=90)
    custom = item_payload(trip["id"], position=1, custom_title="Отель", custom_lat=54.71, custom_lon=20.51)
    note = note_payload(trip["id"], item_id=item["id"], photos=["/media/x/1.jpg"])

    pushed = await sync(client, account, trips=[trip], items=[item, custom], notes=[note])
    assert pushed["rejected"] == []
    assert pushed["cursor"] > 0

    # Второе устройство того же пользователя синхронизируется с нуля.
    pulled = await sync(client, account, cursor=0)
    assert [t["id"] for t in pulled["trips"]] == [trip["id"]]
    assert {i["id"] for i in pulled["items"]} == {item["id"], custom["id"]}
    assert pulled["notes"][0]["photos"] == ["/media/x/1.jpg"]
    # Вместе с пунктами приходят карточки мест — для офлайн-просмотра.
    assert [p["name"] for p in pulled["places"]] == ["Музей янтаря"]
    assert pulled["cursor"] == pushed["cursor"]

    # Дальше изменений нет.
    idle = await sync(client, account, cursor=pulled["cursor"])
    assert idle["trips"] == idle["items"] == idle["notes"] == []
    assert idle["cursor"] == pulled["cursor"]


async def test_only_changes_after_cursor_are_returned(client, make_account):
    account = await make_account()
    first = trip_payload(title="Первая")
    cursor = (await sync(client, account, trips=[first]))["cursor"]

    second = trip_payload(title="Вторая")
    await sync(client, account, cursor=cursor, trips=[second])

    other_device = await sync(client, account, cursor=cursor)
    assert [t["title"] for t in other_device["trips"]] == ["Вторая"]


async def test_newer_edit_wins(client, make_account):
    account = await make_account()
    trip = trip_payload(title="Черновик", updated_at=now_iso(-100))
    cursor = (await sync(client, account, trips=[trip]))["cursor"]

    # Устройство A переименовало позже, устройство B — раньше, но синхронизируется вторым.
    await sync(client, account, cursor=cursor, trips=[{**trip, "title": "От A", "updated_at": now_iso(-10)}])
    late = await sync(
        client, account, cursor=cursor, trips=[{**trip, "title": "От B", "updated_at": now_iso(-50)}]
    )

    # Правка B отброшена, а в ответе пришла актуальная версия, чтобы B её принял.
    assert [t["title"] for t in late["trips"]] == ["От A"]
    assert (await client.get(f"/trips/{trip['id']}", headers=account.headers)).json()["trip"][
        "title"
    ] == "От A"


async def test_stale_push_gets_server_version_even_with_current_cursor(client, make_account):
    account = await make_account()
    trip = trip_payload(title="Свежая", updated_at=now_iso(-10))
    cursor = (await sync(client, account, trips=[trip]))["cursor"]

    # Курсор уже актуален, но устройство прислало устаревшую правку (например, часы отстают).
    result = await sync(
        client, account, cursor=cursor, trips=[{**trip, "title": "Старая", "updated_at": now_iso(-500)}]
    )
    assert [t["title"] for t in result["trips"]] == ["Свежая"]


async def test_future_timestamp_is_clamped(client, make_account):
    account = await make_account()
    trip = trip_payload(title="Из будущего", updated_at=now_iso(3600 * 24))
    await sync(client, account, trips=[trip])

    # Если бы время не привели к серверному, эта правка проиграла бы «будущей».
    fixed = await sync(client, account, trips=[{**trip, "title": "Исправлено", "updated_at": now_iso(60)}])
    assert [t["title"] for t in fixed["trips"]] == ["Исправлено"]


async def test_deletion_propagates_as_tombstone(client, make_account):
    account = await make_account()
    trip = trip_payload()
    item = item_payload(trip["id"], custom_title="Точка")
    cursor = (await sync(client, account, trips=[trip], items=[item]))["cursor"]

    await sync(
        client, account, cursor=cursor, items=[{**item, "deleted_at": now_iso(1), "updated_at": now_iso(1)}]
    )

    # Устройство, знавшее о пункте, получает метку удаления.
    known = await sync(client, account, cursor=cursor)
    assert known["items"][0]["deleted_at"] is not None
    # Новое устройство о нём не узнаёт вовсе, и следующая синхронизация его не приносит.
    fresh = await sync(client, account, cursor=0)
    assert fresh["items"] == []
    assert (await sync(client, account, cursor=fresh["cursor"]))["items"] == []

    detail = (await client.get(f"/trips/{trip['id']}", headers=account.headers)).json()
    assert detail["items"] == []


async def test_deleted_trip_disappears(client, make_account):
    account = await make_account()
    trip = trip_payload()
    item = item_payload(trip["id"], custom_title="Точка")
    await sync(client, account, trips=[trip], items=[item])
    await sync(client, account, trips=[{**trip, "deleted_at": now_iso(1), "updated_at": now_iso(1)}])

    assert (await client.get("/trips", headers=account.headers)).json() == []
    assert (await client.get(f"/trips/{trip['id']}", headers=account.headers)).status_code == 404
    fresh = await sync(client, account, cursor=0)
    assert fresh["trips"] == fresh["items"] == []


async def test_users_cannot_touch_each_others_trips(client, make_account):
    owner = await make_account()
    intruder = await make_account()
    trip = trip_payload(title="Моя")
    item = item_payload(trip["id"], custom_title="Моя точка")
    await sync(client, owner, trips=[trip], items=[item])

    own_trip = trip_payload()
    await sync(client, intruder, trips=[own_trip])
    attack = await sync(
        client,
        intruder,
        trips=[{**trip, "title": "Взломано", "updated_at": now_iso(60)}],
        # Чужой пункт в чужой поездке, новый пункт в чужой поездке
        # и попытка перетащить чужой пункт в свою поездку.
        items=[
            {**item, "custom_title": "Взломано", "updated_at": now_iso(60)},
            item_payload(trip["id"], custom_title="Подброшено"),
            {**item, "trip_id": own_trip["id"], "updated_at": now_iso(60)},
        ],
        notes=[note_payload(trip["id"])],
    )
    assert {(r["entity"], r["reason"]) for r in attack["rejected"]} == {
        ("trip", "forbidden"),
        ("item", "forbidden"),
        ("note", "forbidden"),
    }
    assert len(attack["rejected"]) == 5
    # Чужие данные в выдачу не попадают.
    assert [t["id"] for t in attack["trips"]] == [own_trip["id"]]
    assert attack["items"] == []

    detail = (await client.get(f"/trips/{trip['id']}", headers=owner.headers)).json()
    assert detail["trip"]["title"] == "Моя"
    assert [i["custom_title"] for i in detail["items"]] == ["Моя точка"]
    assert detail["notes"] == []
    assert (await client.get(f"/trips/{trip['id']}", headers=intruder.headers)).status_code == 404


async def test_item_with_unknown_place_is_rejected(client, make_account):
    account = await make_account()
    trip = trip_payload()
    ghost = item_payload(trip["id"], place_id=str(uuid.uuid4()))
    result = await sync(client, account, trips=[trip], items=[ghost])
    assert [(r["entity"], r["reason"]) for r in result["rejected"]] == [("item", "place_not_found")]
    assert result["items"] == []


async def test_note_must_reference_item_of_same_trip(client, make_account):
    account = await make_account()
    trip_a, trip_b = trip_payload(), trip_payload()
    item_b = item_payload(trip_b["id"], custom_title="Точка")
    note = note_payload(trip_a["id"], item_id=item_b["id"])
    result = await sync(client, account, trips=[trip_a, trip_b], items=[item_b], notes=[note])
    assert [(r["entity"], r["reason"]) for r in result["rejected"]] == [("note", "item_not_found")]


async def test_trip_list_and_validation(client, make_account):
    account = await make_account()
    trip = trip_payload()
    await sync(client, account, trips=[trip], items=[item_payload(trip["id"], custom_title="Точка")])

    listed = (await client.get("/trips", headers=account.headers)).json()
    assert len(listed) == 1
    assert listed[0]["items_count"] == 1

    reversed_dates = trip_payload(start_date="2027-05-03", end_date="2027-05-01")
    response = await client.post("/sync", json={"trips": [reversed_dates]}, headers=account.headers)
    assert response.status_code == 422
    assert (await client.post("/sync", json={})).status_code == 401
