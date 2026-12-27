import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest

from app.main import app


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


def destination_payload(**overrides) -> dict:
    return {
        "destination_id": 554234,
        "name": "Калининград",
        "region": "Калининградская область",
        "country_code": "RU",
        "country": "Россия",
        "lat": 54.70649,
        "lon": 20.51095,
        "radius_km": 12.5,
        "days": 2,
        "start": None,
        **overrides,
    }


def start_payload(**overrides) -> dict:
    return {"kind": "hotel", "name": "Отель", "lat": 54.71, "lon": 20.5, "hotel_id": None, **overrides}


async def sync(client, account, **body) -> dict:
    response = await client.post("/sync", json=body, headers=account.headers)
    assert response.status_code == 200, response.text
    return response.json()


async def pull(client, account) -> dict:
    """Всё, что получит новое устройство пользователя при первой синхронизации."""
    return await sync(client, account, cursor=0)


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
    assert [t["title"] for t in (await pull(client, account))["trips"]] == ["От A"]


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


async def test_deleted_trip_disappears(client, make_account):
    account = await make_account()
    trip = trip_payload()
    item = item_payload(trip["id"], custom_title="Точка")
    await sync(client, account, trips=[trip], items=[item])
    await sync(client, account, trips=[{**trip, "deleted_at": now_iso(1), "updated_at": now_iso(1)}])

    fresh = await pull(client, account)
    assert fresh["trips"] == fresh["items"] == []


async def test_restored_trip_returns_with_its_content(client, make_account, make_place):
    account = await make_account()
    place_id = await make_place("Музей янтаря", 54.7220, 20.5226)
    past = {"updated_at": now_iso(-100)}
    trip, other = trip_payload(title="Прежнее", **past), trip_payload(**past)
    item = item_payload(trip["id"], place_id=place_id, **past)
    dropped_item = item_payload(trip["id"], custom_title="Лишняя точка", **past)
    note = note_payload(trip["id"], item_id=item["id"], **past)
    dropped_note = note_payload(trip["id"], **past)
    cursor = (
        await sync(
            client,
            account,
            trips=[trip, other],
            items=[item, dropped_item, item_payload(other["id"], **past)],
            notes=[note, dropped_note, note_payload(other["id"], **past)],
        )
    )["cursor"]
    # Пункт и заметку удалили по отдельности, ещё до удаления поездки.
    gone = {"deleted_at": now_iso(-80), "updated_at": now_iso(-80)}
    cursor = (
        await sync(
            client, account, cursor=cursor, items=[{**dropped_item, **gone}], notes=[{**dropped_note, **gone}]
        )
    )["cursor"]

    # Первое устройство удаляет поездку и стирает её у себя вместе с содержимым.
    deleted = {**trip, "deleted_at": now_iso(-50), "updated_at": now_iso(-50)}
    first = await sync(client, account, cursor=cursor, trips=[deleted])
    assert first["trips"][0]["deleted_at"] is not None

    # Второе об удалении не знало и правит поездку позже.
    edited = {**trip, "title": "Новое", "updated_at": now_iso(-10)}
    second = await sync(client, account, cursor=cursor, trips=[edited])

    restored = await sync(client, account, cursor=first["cursor"])
    for result in (restored, second):
        assert [(t["title"], t["deleted_at"]) for t in result["trips"]] == [("Новое", None)]
        assert [(i["id"], i["deleted_at"]) for i in result["items"]] == [(item["id"], None)]
        assert [(n["id"], n["deleted_at"]) for n in result["notes"]] == [(note["id"], None)]
        assert [p["id"] for p in result["places"]] == [place_id]
    # Сами пункты никто не правил: время правки прежнее, иначе они побеждали бы чужие правки.
    assert datetime.fromisoformat(restored["items"][0]["updated_at"]) == datetime.fromisoformat(
        item["updated_at"]
    )

    # Обычная правка поездки её содержимое заново не рассылает.
    renamed = {**edited, "title": "Ещё новее", "updated_at": now_iso()}
    after = await sync(client, account, cursor=restored["cursor"], trips=[renamed])
    assert [t["title"] for t in after["trips"]] == ["Ещё новее"]
    assert after["items"] == after["notes"] == []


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

    # У владельца всё осталось как было.
    untouched = await pull(client, owner)
    assert [t["title"] for t in untouched["trips"]] == ["Моя"]
    assert [i["custom_title"] for i in untouched["items"]] == ["Моя точка"]
    assert untouched["notes"] == []
    # Взломщик чужую поездку не видит и при синхронизации с нуля.
    assert [t["id"] for t in (await pull(client, intruder))["trips"]] == [own_trip["id"]]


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


def rejections(result: dict) -> set[tuple[str, str, str]]:
    return {(r["entity"], r["id"], r["reason"]) for r in result["rejected"]}


async def test_invalid_trip_does_not_block_the_rest(client, make_account):
    account = await make_account()
    good, bad = trip_payload(title="Хорошая"), trip_payload(title="я" * 201)

    result = await sync(client, account, trips=[bad, good])
    assert result["rejected"] == [{"entity": "trip", "id": bad["id"], "reason": "invalid"}]
    assert [t["id"] for t in result["trips"]] == [good["id"]]

    # Повтор с тем же содержимым ничего не портит: ответ тот же, принятая поездка на месте.
    again = await sync(client, account, cursor=result["cursor"], trips=[bad])
    assert again["rejected"] == result["rejected"]
    assert [t["id"] for t in (await pull(client, account))["trips"]] == [good["id"]]


@pytest.mark.parametrize(
    "overrides",
    [
        {"title": ""},
        {"title": None},
        {"title": "a\u0000b"},
        {"description": "\u0000"},
        {"cover_url": "/media/\u0000.jpg"},
        {"start_date": "2027-05-03", "end_date": "2027-05-01"},
        {"updated_at": "вчера"},
        # Момент, который не выражается в UTC: до первого года и после последнего.
        {"updated_at": "0001-01-01T00:00:00+14:00"},
        {"deleted_at": "9999-12-31T23:59:59-12:00"},
        {"deleted_at": "0001-01-01T00:00:00Z"},
    ],
)
async def test_invalid_trip_content(client, make_account, overrides):
    account = await make_account()
    good, bad = trip_payload(), trip_payload(**overrides)
    result = await sync(client, account, trips=[bad, good])
    assert rejections(result) == {("trip", bad["id"], "invalid")}
    assert [t["id"] for t in result["trips"]] == [good["id"]]


@pytest.mark.parametrize("field", ["title", "description"])
async def test_lone_surrogate_in_text_is_invalid(client, make_account, field):
    account = await make_account()
    bad = trip_payload(**{field: "\ud800"})
    # json.dumps оставляет такой символ экранированным; httpx сам закодировать его не может.
    headers = {**account.headers, "Content-Type": "application/json"}
    response = await client.post("/sync", content=json.dumps({"trips": [bad]}), headers=headers)
    assert response.status_code == 200, response.text
    assert rejections(response.json()) == {("trip", bad["id"], "invalid")}


async def test_destinations_reach_another_device(client, make_account):
    account = await make_account()
    # Направлений и отелей с такими номерами в справочниках нет: поездка хранит снимок.
    destinations = [
        destination_payload(start=start_payload(hotel_id=str(uuid.uuid4()))),
        destination_payload(
            destination_id=None,
            name="Точка на карте",
            region=None,
            country_code=None,
            country=None,
            radius_km=50,
            days=366,
            start=start_payload(kind="point", name=None),
        ),
        # Вернулись в первый город. Дней в сумме больше, чем в поездке, — это не отказ.
        destination_payload(days=1, start=start_payload(hotel_id=2**63 - 1)),
    ]
    trip = trip_payload(destinations=destinations)
    pushed = await sync(client, account, trips=[trip])
    assert pushed["rejected"] == []
    assert pushed["trips"][0]["destinations"] == destinations
    assert (await pull(client, account))["trips"][0]["destinations"] == destinations


async def test_trip_without_destinations_field(client, make_account):
    account = await make_account()
    trip = trip_payload(updated_at=now_iso(-100))
    # Поездка от приложения, которое о направлениях не знает.
    created = await sync(client, account, trips=[trip])
    assert created["trips"][0]["destinations"] == []

    destinations = [destination_payload()]
    await sync(client, account, trips=[{**trip, "destinations": destinations, "updated_at": now_iso(-80)}])
    # Оно же переименовывает, удаляет и возвращает поездку — направления остаются.
    for change in ({"title": "Новое"}, {"deleted_at": now_iso()}, {"title": "Вернулась"}):
        edit = {**trip, **change, "updated_at": now_iso()}
        (stored,) = (await sync(client, account, cursor=created["cursor"], trips=[edit]))["trips"]
        assert stored["title"] == edit["title"]
        assert stored["destinations"] == destinations

    # Пустой список — это уже правка: пользователь убрал города.
    cleared = {**trip, "destinations": [], "updated_at": now_iso(1)}
    assert (await sync(client, account, trips=[cleared]))["trips"][0]["destinations"] == []


async def test_stale_destinations_lose(client, make_account):
    account = await make_account()
    trip = trip_payload(destinations=[destination_payload(name="Свежий")], updated_at=now_iso(-10))
    cursor = (await sync(client, account, trips=[trip]))["cursor"]
    old = {**trip, "destinations": [], "updated_at": now_iso(-50)}
    result = await sync(client, account, cursor=cursor, trips=[old])
    assert result["trips"][0]["destinations"] == trip["destinations"]


async def test_number_of_destinations_is_limited(client, make_account):
    account = await make_account()
    most = trip_payload(destinations=[destination_payload()] * 20)
    excess = trip_payload(destinations=[destination_payload()] * 21)
    result = await sync(client, account, trips=[most, excess])
    assert rejections(result) == {("trip", excess["id"], "invalid")}
    assert len(result["trips"][0]["destinations"]) == 20


@pytest.mark.parametrize(
    "destinations",
    [
        None,
        {},
        ["Калининград"],
        *(
            [destination_payload(**overrides)]
            for overrides in (
                {"destination_id": 2**31},
                {"name": ""},
                {"name": None},
                {"name": "я" * 201},
                {"name": "a\u0000b"},
                {"name": "\ud800"},
                {"region": "\u0000"},
                {"country_code": "\u0000"},
                {"country": "\u0000"},
                {"lat": 90.1},
                {"lat": float("nan")},
                {"lon": -180.1},
                {"lon": float("-inf")},
                {"radius_km": 0},
                {"radius_km": 50.1},
                {"radius_km": float("nan")},
                {"radius_km": float("inf")},
                {"days": 0},
                {"days": 367},
                {"days": 1.5},
                {"days": float("nan")},
                {"start": {}},
                {"start": start_payload(kind="airport")},
                {"start": start_payload(name="я" * 301)},
                {"start": start_payload(name="\u0000")},
                {"start": start_payload(lat=None)},
                {"start": start_payload(lat=float("nan"))},
                {"start": start_payload(lon=float("inf"))},
                {"start": start_payload(hotel_id="\u0000")},
                {"start": start_payload(hotel_id=2**63)},
                {"start": start_payload(hotel_id=float("nan"))},
            )
        ),
    ],
)
async def test_invalid_destinations(client, make_account, destinations):
    account = await make_account()
    good = trip_payload(destinations=[destination_payload()], updated_at=now_iso(-10))
    cursor = (await sync(client, account, trips=[good]))["cursor"]

    async def push(*trips: dict) -> dict:
        # NaN, бесконечность и половину суррогатной пары httpx сам не закодирует.
        headers = {**account.headers, "Content-Type": "application/json"}
        body = json.dumps({"cursor": cursor, "trips": trips})
        response = await client.post("/sync", content=body, headers=headers)
        assert response.status_code == 200, response.text
        return response.json()

    new = trip_payload(destinations=destinations)
    edit = {**good, "title": "Новое", "destinations": destinations, "updated_at": now_iso()}
    result = await push(new, edit)
    assert rejections(result) == {("trip", new["id"], "invalid"), ("trip", good["id"], "invalid")}
    assert result["trips"] == []
    (stored,) = (await pull(client, account))["trips"]
    assert (stored["title"], stored["destinations"]) == (good["title"], good["destinations"])

    # Удаление принимается и с таким содержимым, сохранённые направления не меняются.
    (removed,) = (await push({**edit, "deleted_at": now_iso()}))["trips"]
    assert removed["deleted_at"] is not None
    assert removed["destinations"] == good["destinations"]


async def test_travel_profile_reaches_another_device(client, make_account):
    account = await make_account()
    trips = [trip_payload(travel_profile=profile) for profile in ("foot", "car", None)]
    # Поездка от приложения, которое о способе передвижения не знает.
    trips.append(trip_payload())
    expected = {trip["id"]: trip.get("travel_profile") for trip in trips}
    pushed = await sync(client, account, trips=trips)
    assert pushed["rejected"] == []
    for result in (pushed, await pull(client, account)):
        assert {trip["id"]: trip["travel_profile"] for trip in result["trips"]} == expected


async def test_trip_without_travel_profile_field(client, make_account):
    account = await make_account()
    trip = trip_payload(updated_at=now_iso(-100))
    chosen = {**trip, "travel_profile": "car", "updated_at": now_iso(-80)}
    cursor = (await sync(client, account, trips=[chosen]))["cursor"]
    # Прежнее приложение переименовывает, удаляет и возвращает поездку — выбор остаётся.
    for change in ({"title": "Новое"}, {"deleted_at": now_iso()}, {"title": "Вернулась"}):
        edit = {**trip, **change, "updated_at": now_iso()}
        (stored,) = (await sync(client, account, cursor=cursor, trips=[edit]))["trips"]
        assert stored["title"] == edit["title"]
        assert stored["travel_profile"] == "car"

    # null — это уже правка: выбор убран.
    cleared = {**trip, "travel_profile": None, "updated_at": now_iso(1)}
    assert (await sync(client, account, trips=[cleared]))["trips"][0]["travel_profile"] is None
    assert (await pull(client, account))["trips"][0]["travel_profile"] is None


@pytest.mark.parametrize("old_profile", ["foot", None])
async def test_latest_travel_profile_wins(client, make_account, old_profile):
    account = await make_account()
    trip = trip_payload(travel_profile="foot", updated_at=now_iso(-50))
    await sync(client, account, trips=[trip])
    newer = {**trip, "travel_profile": "car", "updated_at": now_iso(-10)}
    changed = await sync(client, account, trips=[newer])
    assert changed["trips"][0]["travel_profile"] == "car"
    old = {**trip, "travel_profile": old_profile, "updated_at": now_iso(-30)}
    result = await sync(client, account, cursor=changed["cursor"], trips=[old])
    assert result["trips"][0]["travel_profile"] == "car"


@pytest.mark.parametrize("profile", ["bus", "", "Car", 1, True, [], {}])
async def test_invalid_travel_profile(client, make_account, profile):
    account = await make_account()
    saved = trip_payload(travel_profile="car", updated_at=now_iso(-10))
    cursor = (await sync(client, account, trips=[saved]))["cursor"]
    new, good = trip_payload(travel_profile=profile), trip_payload(travel_profile="foot")
    edit = {**saved, "title": "Новое", "travel_profile": profile, "updated_at": now_iso()}
    result = await sync(client, account, cursor=cursor, trips=[new, edit, good])
    assert rejections(result) == {("trip", new["id"], "invalid"), ("trip", saved["id"], "invalid")}
    assert [t["id"] for t in result["trips"]] == [good["id"]]
    stored = {t["id"]: t for t in (await pull(client, account))["trips"]}
    assert stored.keys() == {saved["id"], good["id"]}
    assert (stored[saved["id"]]["title"], stored[saved["id"]]["travel_profile"]) == (saved["title"], "car")


async def test_archived_reaches_another_device(client, make_account):
    account = await make_account()
    trip = trip_payload(updated_at=now_iso(-50))
    # Новая поездка без поля — не в архиве, но в ответе поле есть всегда.
    first = await sync(client, account, trips=[trip])
    assert first["trips"][0]["archived"] is False

    cursor = first["cursor"]
    for value, offset in ((True, -40), (False, -30)):
        edit = {**trip, "archived": value, "updated_at": now_iso(offset)}
        assert (await sync(client, account, trips=[edit]))["trips"][0]["archived"] is value
        # Другое устройство узнаёт об отметке по своему курсору, новое — при первой синхронизации.
        changed = await sync(client, account, cursor=cursor)
        assert [(t["id"], t["archived"]) for t in changed["trips"]] == [(trip["id"], value)]
        assert (await pull(client, account))["trips"][0]["archived"] is value
        cursor = changed["cursor"]


async def test_old_app_does_not_reset_archived(client, make_account):
    account = await make_account()
    trip = trip_payload(archived=True, updated_at=now_iso(-50))
    await sync(client, account, trips=[trip])

    # Прежнее приложение правит название и о поле не знает.
    edit = {**trip, "title": "Новое название", "updated_at": now_iso(-10)}
    del edit["archived"]
    await sync(client, account, trips=[edit])
    stored = (await pull(client, account))["trips"][0]
    assert (stored["title"], stored["archived"]) == ("Новое название", True)

    # Более ранний возврат из архива проигрывает целиком, как и любая устаревшая правка.
    late = {**trip, "archived": False, "updated_at": now_iso(-30)}
    result = await sync(client, account, cursor=2**62, trips=[late])
    assert (result["trips"][0]["title"], result["trips"][0]["archived"]) == ("Новое название", True)


async def test_invalid_items_and_notes_do_not_block_the_rest(client, make_account):
    account = await make_account()
    trip = trip_payload()
    good_item = item_payload(trip["id"], position=2**31 - 1)
    bad_items = [
        {**item_payload(trip["id"]), **overrides}
        for overrides in (
            {"position": 2**31},
            {"position": -1},
            {"day_index": 366},
            {"custom_title": "a\u0000b"},
            {"custom_lat": 91},
            {"trip_id": "не идентификатор"},
        )
    ]
    good_note = note_payload(trip["id"])
    bad_notes = [
        note_payload(trip["id"], **overrides)
        for overrides in (
            {"text": "a\u0000b"},
            {"text": "я" * 20001},
            {"photos": ["/media/\u0000.jpg"]},
            {"created_at": "0001-01-01T00:00:00+14:00"},
        )
    ]

    result = await sync(
        client, account, trips=[trip], items=[*bad_items, good_item], notes=[*bad_notes, good_note]
    )
    assert rejections(result) == {("item", i["id"], "invalid") for i in bad_items} | {
        ("note", n["id"], "invalid") for n in bad_notes
    }
    assert [i["id"] for i in result["items"]] == [good_item["id"]]
    assert [n["id"] for n in result["notes"]] == [good_note["id"]]


async def test_children_of_rejected_new_trip_wait_for_it(client, make_account):
    account = await make_account()
    trip = trip_payload(title="я" * 201)
    item = item_payload(trip["id"], custom_title="Точка")
    trip_note = note_payload(trip["id"])
    item_note = note_payload(trip["id"], item_id=item["id"])
    children = {"items": [item], "notes": [trip_note, item_note]}

    result = await sync(client, account, trips=[trip], **children)
    assert rejections(result) == {
        ("trip", trip["id"], "invalid"),
        ("item", item["id"], "parent_rejected"),
        ("note", trip_note["id"], "parent_rejected"),
        ("note", item_note["id"], "parent_rejected"),
    }
    assert result["trips"] == result["items"] == result["notes"] == []

    # Пользователь исправил название — те же дочерние строки принимаются.
    fixed = await sync(client, account, trips=[{**trip, "title": "Коротко"}], **children)
    assert fixed["rejected"] == []
    assert [t["title"] for t in fixed["trips"]] == ["Коротко"]
    assert [i["id"] for i in fixed["items"]] == [item["id"]]
    assert {n["id"] for n in fixed["notes"]} == {trip_note["id"], item_note["id"]}


async def test_children_of_existing_trip_survive_its_invalid_edit(client, make_account):
    account = await make_account()
    trip = trip_payload(title="Прежнее", updated_at=now_iso(-10))
    await sync(client, account, trips=[trip])

    item = item_payload(trip["id"], custom_title="Точка")
    note = note_payload(trip["id"], item_id=item["id"])
    result = await sync(
        client,
        account,
        trips=[{**trip, "title": "я" * 201, "updated_at": now_iso()}],
        items=[item],
        notes=[note],
    )
    assert rejections(result) == {("trip", trip["id"], "invalid")}

    stored = await pull(client, account)
    assert [t["title"] for t in stored["trips"]] == ["Прежнее"]
    assert [i["id"] for i in stored["items"]] == [item["id"]]
    assert [n["id"] for n in stored["notes"]] == [note["id"]]


async def test_note_of_rejected_item(client, make_account):
    account = await make_account()
    trip = trip_payload()
    known = item_payload(trip["id"], custom_title="Известный", updated_at=now_iso(-10))
    await sync(client, account, trips=[trip], items=[known])

    fresh = item_payload(trip["id"], custom_title="я" * 301)
    known_note = note_payload(trip["id"], item_id=known["id"])
    fresh_note = note_payload(trip["id"], item_id=fresh["id"])
    result = await sync(
        client,
        account,
        items=[{**known, "custom_title": "я" * 301, "updated_at": now_iso()}, fresh],
        notes=[known_note, fresh_note],
    )
    # Пункт, который уже есть на сервере, остаётся годным родителем и после неудачной правки.
    assert rejections(result) == {
        ("item", known["id"], "invalid"),
        ("item", fresh["id"], "invalid"),
        ("note", fresh_note["id"], "parent_rejected"),
    }
    stored = await pull(client, account)
    assert [i["custom_title"] for i in stored["items"]] == ["Известный"]
    assert [n["id"] for n in stored["notes"]] == [known_note["id"]]


async def test_note_of_item_with_unknown_place(client, make_account, make_place):
    account = await make_account()
    trip = trip_payload()
    known = item_payload(trip["id"], custom_title="Известный", updated_at=now_iso(-10))
    await sync(client, account, trips=[trip], items=[known])

    ghost_place = str(uuid.uuid4())
    fresh = item_payload(trip["id"], place_id=ghost_place)
    known_note = note_payload(trip["id"], item_id=known["id"])
    fresh_note = note_payload(trip["id"], item_id=fresh["id"])
    # Этого пункта нет ни в запросе, ни на сервере.
    lost_note = note_payload(trip["id"], item_id=str(uuid.uuid4()))
    result = await sync(
        client,
        account,
        items=[{**known, "place_id": ghost_place, "updated_at": now_iso()}, fresh],
        notes=[known_note, fresh_note, lost_note],
    )
    assert rejections(result) == {
        ("item", known["id"], "place_not_found"),
        ("item", fresh["id"], "place_not_found"),
        ("note", fresh_note["id"], "parent_rejected"),
        ("note", lost_note["id"], "item_not_found"),
    }
    assert [n["id"] for n in result["notes"]] == [known_note["id"]]

    # Место у пункта исправлено — та же заметка принимается.
    place_id = await make_place("Музей янтаря", 54.7220, 20.5226)
    fixed = await sync(client, account, items=[{**fresh, "place_id": place_id}], notes=[fresh_note])
    assert fixed["rejected"] == []
    assert {n["id"] for n in fixed["notes"]} == {known_note["id"], fresh_note["id"]}


async def test_note_of_foreign_item_does_not_reveal_it(client, make_account):
    owner = await make_account()
    intruder = await make_account()
    trip = trip_payload()
    item = item_payload(trip["id"], custom_title="Чужая точка")
    await sync(client, owner, trips=[trip], items=[item])

    own_trip = trip_payload()
    absent = item_payload(trip["id"])
    notes = [note_payload(own_trip["id"], item_id=i["id"]) for i in (item, absent)]
    result = await sync(client, intruder, trips=[own_trip], items=[item, absent], notes=notes)
    # Ответ одинаков для существующего чужого пункта и для выдуманного.
    assert rejections(result) == {
        ("item", item["id"], "forbidden"),
        ("item", absent["id"], "forbidden"),
        ("note", notes[0]["id"], "item_not_found"),
        ("note", notes[1]["id"], "item_not_found"),
    }


async def test_deletion_with_invalid_content_is_applied(client, make_account):
    account = await make_account()
    trip = trip_payload(title="Прежнее", updated_at=now_iso(-10))
    item = item_payload(trip["id"], custom_title="Точка", updated_at=now_iso(-10))
    note = note_payload(trip["id"], text="Текст", updated_at=now_iso(-10))
    cursor = (await sync(client, account, trips=[trip], items=[item], notes=[note]))["cursor"]

    deleted = {"deleted_at": now_iso(), "updated_at": now_iso()}
    body = {
        "trips": [{**trip, "title": "я" * 201, "description": "Новое", **deleted}],
        "items": [{**item, "custom_title": "я" * 301, "trip_id": None, **deleted}],
        "notes": [{**note, "text": "\u0000", **deleted}],
    }
    result = await sync(client, account, cursor=cursor, **body)
    assert result["rejected"] == []
    (got_trip,), (got_item,), (got_note,) = result["trips"], result["items"], result["notes"]
    # Меняются только отметки времени, прежнее содержимое остаётся.
    assert (got_trip["title"], got_trip["description"]) == ("Прежнее", None)
    assert (got_item["custom_title"], got_item["trip_id"]) == ("Точка", trip["id"])
    assert got_note["text"] == "Текст"
    for row in (got_trip, got_item, got_note):
        assert datetime.fromisoformat(row["deleted_at"]) == datetime.fromisoformat(deleted["deleted_at"])
        assert datetime.fromisoformat(row["updated_at"]) == datetime.fromisoformat(deleted["updated_at"])

    # Повтор того же удаления безопасен.
    again = await sync(client, account, cursor=result["cursor"], **body)
    assert again["rejected"] == []
    assert again["trips"] == result["trips"]


async def test_stale_deletion_with_invalid_content_loses(client, make_account):
    account = await make_account()
    trip = trip_payload(title="Свежая", updated_at=now_iso(-10))
    cursor = (await sync(client, account, trips=[trip]))["cursor"]

    old = {**trip, "title": "", "deleted_at": now_iso(-100), "updated_at": now_iso(-100)}
    result = await sync(client, account, cursor=cursor, trips=[old])
    assert result["rejected"] == []
    assert [(t["title"], t["deleted_at"]) for t in result["trips"]] == [("Свежая", None)]


async def test_deletion_with_invalid_content_of_unknown_rows(client, make_account):
    account = await make_account()
    trip = trip_payload()
    ghost_trip = trip_payload(title="я" * 201, deleted_at=now_iso())
    ghost_item = item_payload(trip["id"], position=-1, deleted_at=now_iso())
    ghost_note = note_payload(trip["id"], text="\u0000", deleted_at=now_iso())
    result = await sync(client, account, trips=[trip, ghost_trip], items=[ghost_item], notes=[ghost_note])
    assert rejections(result) == {
        ("trip", ghost_trip["id"], "invalid"),
        ("item", ghost_item["id"], "invalid"),
        ("note", ghost_note["id"], "invalid"),
    }


async def test_deletion_without_usable_edit_time_is_invalid(client, make_account):
    account = await make_account()
    trip = trip_payload()
    await sync(client, account, trips=[trip])
    # Без времени правки нельзя решить, новее ли удаление серверной версии.
    result = await sync(client, account, trips=[{**trip, "deleted_at": now_iso(), "updated_at": None}])
    assert rejections(result) == {("trip", trip["id"], "invalid")}
    assert len((await pull(client, account))["trips"]) == 1


async def test_foreign_rows_with_invalid_content_stay_protected(client, make_account):
    owner = await make_account()
    intruder = await make_account()
    past = now_iso(-10)
    trip = trip_payload(title="Моя", updated_at=past)
    item = item_payload(trip["id"], custom_title="Моя точка", updated_at=past)
    note = note_payload(trip["id"], text="Моя заметка", updated_at=past)
    await sync(client, owner, trips=[trip], items=[item], notes=[note])

    own_trip = trip_payload()
    await sync(client, intruder, trips=[own_trip])
    for deleted_at in (None, now_iso()):
        change = {"deleted_at": deleted_at, "updated_at": now_iso()}
        attack = await sync(
            client,
            intruder,
            trips=[{**trip, "title": "я" * 201, **change}],
            items=[{**item, "trip_id": own_trip["id"], "position": -1, **change}],
            notes=[{**note, "trip_id": own_trip["id"], "text": "\u0000", **change}],
        )
        assert rejections(attack) == {
            ("trip", trip["id"], "forbidden"),
            ("item", item["id"], "forbidden"),
            ("note", note["id"], "forbidden"),
        }
        assert [t["id"] for t in attack["trips"]] == [own_trip["id"]]
        assert attack["items"] == attack["notes"] == []

    untouched = await pull(client, owner)
    assert [t["title"] for t in untouched["trips"]] == ["Моя"]
    assert [i["custom_title"] for i in untouched["items"]] == ["Моя точка"]
    assert [n["text"] for n in untouched["notes"]] == ["Моя заметка"]


@pytest.mark.parametrize("newest_first", [True, False])
# Время из будущего приводится к серверному, но из двух таких строк побеждает всё равно поздняя.
@pytest.mark.parametrize("offset", [0, 3600 * 24])
async def test_duplicate_ids_latest_wins(client, make_account, newest_first, offset):
    account = await make_account()
    old, new = {"updated_at": now_iso(offset - 50)}, {"updated_at": now_iso(offset)}
    trip = trip_payload()
    item = item_payload(trip["id"])
    note = note_payload(trip["id"])
    trips = [{**trip, "title": "Старая", **old}, {**trip, "title": "Новая", **new}]
    items = [{**item, "custom_title": "Старый", **old}, {**item, "custom_title": "Новый", **new}]
    notes = [{**note, "text": "Старый", **old}, {**note, "text": "Новый", **new}]
    if newest_first:
        for rows in (trips, items, notes):
            rows.reverse()

    result = await sync(client, account, trips=trips, items=items, notes=notes)
    assert result["rejected"] == []
    assert [t["title"] for t in result["trips"]] == ["Новая"]
    assert [i["custom_title"] for i in result["items"]] == ["Новый"]
    assert [n["text"] for n in result["notes"]] == ["Новый"]


async def test_duplicate_ids_with_invalid_version(client, make_account):
    account = await make_account()
    first, second = trip_payload(), trip_payload()
    invalid = {"title": "я" * 201}
    result = await sync(
        client,
        account,
        trips=[
            # Недопустимая версия старше допустимой — она уже неважна.
            {**first, **invalid, "updated_at": now_iso(-50)},
            first,
            # Недопустимая версия новее — отвечаем про неё, старую не применяем.
            {**second, "updated_at": now_iso(-50)},
            {**second, **invalid},
        ],
    )
    assert rejections(result) == {("trip", second["id"], "invalid")}
    assert [t["id"] for t in result["trips"]] == [first["id"]]


@pytest.mark.parametrize(
    "body",
    [
        {"trips": {}},
        {"trips": ["строка"]},
        {"trips": [trip_payload() for _ in range(501)]},
        {"trips": [trip_payload(trip_id="не идентификатор")]},
        {"items": [{"trip_id": str(uuid.uuid4())}]},
        {"notes": [note_payload(str(uuid.uuid4()), id=None)]},
        {"cursor": -1},
        {"cursor": 2**63},
        {"cursor": "abc"},
    ],
)
async def test_malformed_request_is_refused(client, make_account, body):
    account = await make_account()
    response = await client.post("/sync", json=body, headers=account.headers)
    assert response.status_code == 422


async def test_largest_cursor_is_accepted(client, make_account):
    account = await make_account()
    assert (await sync(client, account, cursor=2**63 - 1))["cursor"] == 2**63 - 1


async def test_request_schema_describes_row_fields():
    schemas = app.openapi()["components"]["schemas"]
    for field, model, columns in (
        ("trips", "TripData", {"title", "start_date", "end_date"}),
        ("items", "TripItemData", {"trip_id", "position", "day_index"}),
        ("notes", "TripNoteData", {"trip_id", "text", "photos"}),
    ):
        ref = schemas["SyncRequest"]["properties"][field]["items"]["$ref"].rsplit("/", 1)[-1]
        assert ref.startswith(model)
        assert columns <= schemas[ref]["properties"].keys()
        assert "maxLength" in json.dumps(schemas[ref])


async def test_auth_is_required(client):
    assert (await client.post("/sync", json={})).status_code == 401
