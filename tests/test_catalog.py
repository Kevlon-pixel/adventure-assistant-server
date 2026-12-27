import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import JSON, select

from app.core.db import get_sessionmaker
from app.models import Category, Place, Role
from app.schemas.catalog import visit_minutes_sql
from app.services.storage import referenced_media

# Опорные точки в Калининграде.
CATHEDRAL = (54.7065, 20.5120)
AMBER_MUSEUM = (54.7220, 20.5226)
SVETLOGORSK = (54.9439, 20.1514)


async def test_categories_are_seeded(client):
    response = await client.get("/categories")
    assert response.status_code == 200
    slugs = [c["slug"] for c in response.json()]
    assert {"museum", "park", "castle"} <= set(slugs)
    # У каждой категории базового справочника есть группа — по ним приложение делит список.
    groups = {c["slug"]: c["group"] for c in response.json()}
    assert (groups["castle"], groups["museum"], groups["park"]) == ("city", "culture", "nature")
    assert "other" not in groups.values()


async def test_search_and_filters(client, make_place):
    await make_place("Кафедральный собор", *CATHEDRAL, category="religion", popularity=0.9)
    await make_place("Музей янтаря", *AMBER_MUSEUM, category="museum", popularity=0.8)
    await make_place("Променад Светлогорска", *SVETLOGORSK, category="viewpoint", popularity=0.6)

    everything = (await client.get("/places")).json()
    assert everything["total"] == 3
    # По умолчанию — по убыванию известности.
    assert [p["name"] for p in everything["items"]][0] == "Кафедральный собор"

    by_text = (await client.get("/places", params={"q": "янтар"})).json()
    assert [p["name"] for p in by_text["items"]] == ["Музей янтаря"]

    by_category = (await client.get("/places", params={"categories": "museum,viewpoint"})).json()
    assert {p["category"] for p in by_category["items"]} == {"museum", "viewpoint"}

    paged = (await client.get("/places", params={"limit": 1, "offset": 1})).json()
    assert paged["total"] == 3
    assert len(paged["items"]) == 1


async def test_geo_search(client, make_place):
    await make_place("Кафедральный собор", *CATHEDRAL)
    await make_place("Музей янтаря", *AMBER_MUSEUM)
    await make_place("Променад Светлогорска", *SVETLOGORSK)

    near = (
        await client.get(
            "/places",
            params={"lat": CATHEDRAL[0], "lon": CATHEDRAL[1], "radius_m": 5000, "sort": "distance"},
        )
    ).json()
    assert [p["name"] for p in near["items"]] == ["Кафедральный собор", "Музей янтаря"]
    assert near["items"][0]["distance_m"] < 1
    # От собора до музея янтаря около 1,9 км по прямой.
    assert 1500 < near["items"][1]["distance_m"] < 2300

    in_box = (await client.get("/places", params={"bbox": "20.0,54.9,20.3,55.0"})).json()
    assert [p["name"] for p in in_box["items"]] == ["Променад Светлогорска"]

    assert (await client.get("/places", params={"sort": "distance"})).status_code == 422
    assert (await client.get("/places", params={"lat": 54.7})).status_code == 422
    assert (await client.get("/places", params={"bbox": "1,2,3"})).status_code == 422


WORLD = {
    "Калининград": (54.7065, 20.5120),
    "Мурманск": (68.97, 33.07),
    "Владивосток": (43.12, 131.89),
    "Уэлен": (66.16, -169.81),
    "Окленд": (-36.85, 174.76),
    "Лима": (-12.05, -77.04),
    "Нулевой остров": (0.0, 0.0),
    "Полюс": (-90.0, 0.0),
}


@pytest.mark.parametrize(
    ("bbox", "expected"),
    [
        ("-180,-90,180,90", set(WORLD)),
        # Карту отдалили сильнее, чем есть мира.
        ("-200,-100,200,100", set(WORLD)),
        ("-180,0,180,90", {"Калининград", "Мурманск", "Владивосток", "Уэлен", "Нулевой остров"}),
        ("-175,-80,175,80", set(WORLD) - {"Полюс"}),
        ("-100,-60,100,60", {"Калининград", "Лима", "Нулевой остров"}),
        ("0,-90,180,90", set(WORLD) - {"Уэлен", "Лима"}),
        # Параллель, а не дуга: у дуги между углами 54° и 0…140° середина выше 70°.
        ("0,54,140,60", {"Калининград"}),
        ("20,-90,21,90", {"Калининград"}),
        # Через 180-й меридиан, обеими записями.
        ("130,-50,-160,70", {"Владивосток", "Уэлен", "Окленд"}),
        ("130,-50,200,70", {"Владивосток", "Уэлен", "Окленд"}),
        ("-230,-50,-160,70", {"Владивосток", "Уэлен", "Окленд"}),
        ("170,60,-165,70", {"Уэлен"}),
        # Обычные рамки: как и раньше.
        ("20,54,21,55", {"Калининград"}),
        ("21,55,20,54", {"Калининград"}),
        ("174,-37,-178,-36", {"Окленд"}),
    ],
)
async def test_wide_bbox(client, make_place, bbox, expected):
    for name, (lat, lon) in WORLD.items():
        await make_place(name, lat, lon)
    response = await client.get("/places", params={"bbox": bbox})
    assert response.status_code == 200
    assert {p["name"] for p in response.json()["items"]} == expected
    assert response.json()["total"] == len(expected)


async def test_only_editors_change_catalog(client, make_account):
    user = await make_account()
    moderator = await make_account(Role.moderator)
    payload = {"name": "Форт №5", "category": "castle", "lat": 54.7525, "lon": 20.4411}

    assert (await client.post("/places", json=payload)).status_code == 401
    assert (await client.post("/places", json=payload, headers=user.headers)).status_code == 403

    created = await client.post("/places", json=payload, headers=moderator.headers)
    assert created.status_code == 201
    place = created.json()
    assert place["category"] == "castle"
    assert abs(place["lat"] - 54.7525) < 1e-6 and abs(place["lon"] - 20.4411) < 1e-6
    # Своей оценки времени у места нет — подставляется типовая для категории.
    assert place["visit_duration_min"] == 60

    bad_category = await client.post(
        "/places", json={**payload, "category": "nope"}, headers=moderator.headers
    )
    assert bad_category.status_code == 422


async def test_edits_invalidate_cache(client, make_account):
    moderator = await make_account(Role.moderator)
    payload = {"name": "Музей Мирового океана", "category": "museum", "lat": 54.7063, "lon": 20.4995}

    assert (await client.get("/places")).json()["total"] == 0  # ответ попадает в кэш
    place = (await client.post("/places", json=payload, headers=moderator.headers)).json()
    assert (await client.get("/places")).json()["total"] == 1

    assert (await client.get(f"/places/{place['id']}")).json()["name"] == "Музей Мирового океана"
    renamed = await client.patch(
        f"/places/{place['id']}",
        json={"name": "Музей океана", "lat": 54.7, "lon": 20.5},
        headers=moderator.headers,
    )
    assert renamed.status_code == 200
    fetched = (await client.get(f"/places/{place['id']}")).json()
    assert fetched["name"] == "Музей океана"
    assert abs(fetched["lat"] - 54.7) < 1e-6

    assert (await client.delete(f"/places/{place['id']}", headers=moderator.headers)).status_code == 204
    assert (await client.get(f"/places/{place['id']}")).status_code == 404
    assert (await client.get("/places")).json()["total"] == 0


@pytest.mark.parametrize(
    ("category", "name", "popularity", "minutes"),
    [
        ("museum", "Лувр", 0.94, 180),
        ("museum", "Музей", 0.85, 180),
        ("museum", "Музей", 0.84, 120),
        ("museum", "Музей", 0.79, 120),
        ("museum", "Музей", 0.78, 90),
        ("park", "Сад", 0.79, 120),
        ("park", "Сад", 0.78, 60),
        ("monument", "Эйфелева башня", 0.94, 120),
        ("sight", "Tokyo Skytree", 0.9, 120),
        ("architecture", "Останкинская телебашня", 0.899, 90),
        ("architecture", "Eiffel TOWER", 0.79, 90),
        ("architecture", "Кривая башня", 0.78, 20),
        ("monument", "Арка", 0.95, 45),
        ("architecture", "Мост", 0.79, 45),
        ("sight", "Площадь", 0.79, 45),
        ("sight", "Площадь", 0.78, 30),
        ("religion", "Собор", 0.85, 60),
        ("religion", "Собор", 0.84, 30),
        ("museum", "Исаакиевский собор", 0.9, 60),
        ("museum", "Храм-музей истории", 0.9, 180),
        ("museum", "Крейсер «Аврора»", 0.9, 90),
        ("museum", "Подводная лодка Б-413", 0.56, 90),
        ("castle", "Московский Кремль", 0.91, 120),
        ("castle", "Большой Кремлёвский дворец", 0.8, 60),
        ("castle", "Башня Дона", 0.95, 60),
    ],
)
async def test_known_places_take_more_time(client, make_place, category, name, popularity, minutes):
    place_id = await make_place(name, 54.7, 20.5, category=category, popularity=popularity)
    assert (await client.get(f"/places/{place_id}")).json()["visit_duration_min"] == minutes
    assert await minutes_in_queries() == [minutes]


async def test_tower_of_a_fortress_and_own_time(client, make_place):
    """Кремлёвскую башню смотрят снаружи. В описании Останкинской башни кремля нет."""
    sights = {"category": "architecture", "popularity": 0.95}
    wall = "Проездная башня стены Московского Кремля"
    ids = [
        await make_place("Троицкая башня", 54.7, 20.5, description=wall, **sights),
        await make_place("Останкинская башня", 54.7, 20.5, description="Телебашня в Москве", **sights),
        await make_place("Своё время", 54.7, 20.5, visit_duration_min=10, **sights),
    ]
    shown = [(await client.get(f"/places/{place_id}")).json()["visit_duration_min"] for place_id in ids]
    assert shown == [45, 120, 10]
    assert await minutes_in_queries() == sorted(shown)


@pytest.mark.parametrize(
    ("name", "description", "minutes"),
    [
        ("Спас на Крови", "Спас на Крови\u0301 — Правосла\u0301вный храм-памятник в Санкт-Петербурге", 60),
        ("Аргонавт", "Argonaute — французская подводная лодка", 90),
        ("Музей флота", "Крейсер, корабль и ледокол", 180),
        # О чём говорится дальше первых строк, к самому месту не относится.
        ("Эрмитаж", "Художественный музей. " + "Картины. " * 20 + "Рядом православный храм и крейсер", 180),
        ("Эрмитаж", None, 180),
    ],
)
async def test_churches_and_ships_among_museums(client, make_place, name, description, minutes):
    """Их узнают и по описанию: в нём стоят ударения, а название бывает коротким."""
    place_id = await make_place(name, 54.7, 20.5, popularity=0.9, description=description)
    assert (await client.get(f"/places/{place_id}")).json()["visit_duration_min"] == minutes
    assert await minutes_in_queries() == [minutes]


async def minutes_in_queries() -> list[int]:
    async with get_sessionmaker()() as session:
        query = (
            select(visit_minutes_sql()).select_from(Place).join(Category, Category.id == Place.category_id)
        )
        return sorted(await session.scalars(query))


async def test_calculated_time_is_not_saved_as_own(client, make_account, make_place):
    """Экран модератора возвращает время, которое показал сервер, вместе с остальными полями."""
    editor = await make_account(role=Role.moderator)
    place_id = await make_place("Эйфелева башня", 54.7, 20.5, category="monument", popularity=0.94)

    async def save(**fields) -> tuple[int, int | None]:
        response = await client.patch(f"/places/{place_id}", json=fields, headers=editor.headers)
        assert response.status_code == 200, response.text
        async with get_sessionmaker()() as session:
            own = await session.scalar(select(Place.visit_duration_min))
        return response.json()["visit_duration_min"], own

    assert await save(name="Башня Эйфеля", visit_duration_min=120) == (120, None)
    # Место сменило категорию — вместе с ней меняется и посчитанное время.
    assert await save(category="museum", visit_duration_min=120) == (180, None)
    assert await save(visit_duration_min=75) == (75, 75)
    assert await save(visit_duration_min=75, popularity=0.9) == (75, 75)
    assert await save(visit_duration_min=None) == (180, None)


async def test_unpublished_places_are_hidden_from_users(client, make_account):
    moderator = await make_account(Role.moderator)
    user = await make_account()
    payload = {"name": "Черновик", "category": "museum", "lat": 54.7, "lon": 20.5, "is_published": False}
    place = (await client.post("/places", json=payload, headers=moderator.headers)).json()

    assert (await client.get("/places")).json()["total"] == 0
    assert (await client.get(f"/places/{place['id']}")).status_code == 404
    # Обычный пользователь не получает черновики, даже если попросит.
    asked = await client.get("/places", params={"include_unpublished": True}, headers=user.headers)
    assert asked.json()["total"] == 0

    drafts = await client.get("/places", params={"include_unpublished": True}, headers=moderator.headers)
    assert drafts.json()["total"] == 1
    assert (await client.get(f"/places/{place['id']}", headers=moderator.headers)).status_code == 200


async def test_category_management(client, make_account, make_place):
    moderator = await make_account(Role.moderator)
    created = await client.post(
        "/categories", json={"slug": "test_food", "name": "Гастрономия"}, headers=moderator.headers
    )
    assert created.status_code == 201
    category_id = created.json()["id"]
    # Группу можно не указывать — категория попадает в «прочее»; потом её можно сменить.
    assert created.json()["group"] == "other"
    moved = await client.patch(
        f"/categories/{category_id}", json={"group": "culture"}, headers=moderator.headers
    )
    assert moved.json()["group"] == "culture" and moved.json()["name"] == "Гастрономия"
    unknown = await client.patch(
        f"/categories/{category_id}", json={"group": "space"}, headers=moderator.headers
    )
    assert unknown.status_code == 422
    # Новая категория встаёт в конец списка, а не перед теми, что уже были.
    assert [c["slug"] for c in (await client.get("/categories")).json()][-1] == "test_food"

    duplicate = await client.post(
        "/categories", json={"slug": "test_food", "name": "Ещё раз"}, headers=moderator.headers
    )
    assert duplicate.status_code == 409

    await make_place("Рыбная биржа", 54.708, 20.509, category="test_food")
    assert (await client.delete(f"/categories/{category_id}", headers=moderator.headers)).status_code == 409


async def test_cities_are_derived_from_places(client, make_place):
    await make_place("Кафедральный собор", *CATHEDRAL, city="Калининград")
    await make_place("Музей янтаря", *AMBER_MUSEUM, city="Калининград")
    await make_place("Променад", *SVETLOGORSK, city="Светлогорск")
    await make_place("Без города", 54.5, 21.0)
    await make_place("Черновик", 54.6, 21.5, city="Черняховск", is_published=False)

    cities = (await client.get("/cities")).json()
    assert [(c["name"], c["places_count"]) for c in cities] == [("Калининград", 2), ("Светлогорск", 1)]
    # Центр города — середина между его местами.
    assert abs(cities[0]["lat"] - (CATHEDRAL[0] + AMBER_MUSEUM[0]) / 2) < 1e-3
    assert abs(cities[0]["lon"] - (CATHEDRAL[1] + AMBER_MUSEUM[1]) / 2) < 1e-3


async def synced(client, account, **body) -> dict:
    response = await client.post("/sync", json=body, headers=account.headers)
    assert response.status_code == 200, response.text
    return response.json()


def trip_with(place_id: str) -> tuple[dict, dict]:
    now = datetime.now(UTC).isoformat()
    trip = {
        "id": str(uuid.uuid4()),
        "title": "Калининград",
        "start_date": "2027-05-01",
        "end_date": "2027-05-03",
        "updated_at": now,
    }
    item = {
        "id": str(uuid.uuid4()),
        "trip_id": trip["id"],
        "place_id": place_id,
        "day_index": 0,
        "position": 0,
        "updated_at": now,
    }
    return trip, item


def later(row: dict, seconds: int = 5, **changes) -> dict:
    moment = datetime.fromisoformat(row["updated_at"]) + timedelta(seconds=seconds)
    return row | {"updated_at": moment.isoformat()} | changes


async def stored_place(place_id: str) -> Place | None:
    async with get_sessionmaker()() as session:
        return await session.get(Place, uuid.UUID(place_id))


async def test_removed_place_stays_in_trips(client, make_account, make_place):
    owner, moderator = await make_account(), await make_account(Role.moderator)
    place_id = await make_place("Музей янтаря", *AMBER_MUSEUM)
    trip, item = trip_with(place_id)
    first = await synced(client, owner, trips=[trip], items=[item])
    assert first["rejected"] == []

    url = f"/places/{place_id}"
    assert (await client.delete(url, headers=moderator.headers)).status_code == 204
    # Для каталога места нет, в том числе для модератора.
    drafts = await client.get("/places", params={"include_unpublished": True}, headers=moderator.headers)
    assert drafts.json() == {"items": [], "total": 0}
    assert (await client.get(url)).status_code == 404
    assert (await client.get(url, headers=moderator.headers)).status_code == 404
    edit = await client.patch(url, json={"is_published": True}, headers=moderator.headers)
    assert edit.status_code == 404
    assert (await client.delete(url, headers=moderator.headers)).status_code == 404

    # Новое устройство получает пункт вместе с названием и координатами места.
    fresh = await synced(client, owner, cursor=0)
    assert fresh["items"][0]["place_id"] == place_id
    assert (fresh["places"][0]["name"], fresh["places"][0]["lat"]) == ("Музей янтаря", AMBER_MUSEUM[0])

    # Пункт со скрытым местом можно править, и новый с ним тоже принимается.
    _, another = trip_with(place_id)
    another["trip_id"] = trip["id"]
    pushed = await synced(
        client, owner, cursor=first["cursor"], items=[later(item, duration_min=90), another]
    )
    assert pushed["rejected"] == []
    assert {i["place_id"] for i in pushed["items"]} == {place_id}
    assert [p["id"] for p in pushed["places"]] == [place_id]


async def test_place_outside_trips_is_deleted(client, make_account, make_place):
    owner, moderator = await make_account(), await make_account(Role.moderator)
    unused = await make_place("Блошиный рынок", *CATHEDRAL)
    in_deleted_trip = await make_place("Музей янтаря", *AMBER_MUSEUM)
    trip, item = trip_with(in_deleted_trip)
    await synced(client, owner, trips=[trip], items=[item])
    deleted = later(trip, 5, deleted_at=later(trip)["updated_at"])
    cursor = (await synced(client, owner, trips=[deleted]))["cursor"]

    for place_id in (unused, in_deleted_trip):
        assert (await client.delete(f"/places/{place_id}", headers=moderator.headers)).status_code == 204
        assert await stored_place(place_id) is None
    # Устройствам об этом знать незачем: поездка удалена.
    assert (await synced(client, owner, cursor=cursor))["items"] == []

    # Поездку вернули более поздней правкой: пункт не остался без названия.
    restored = (await synced(client, owner, cursor=cursor, trips=[later(trip, 60)]))["items"][0]
    assert (restored["place_id"], restored["custom_title"]) == (None, "Музей янтаря")
    assert (restored["custom_lat"], restored["custom_lon"]) == AMBER_MUSEUM


async def test_removed_places_do_not_hold_their_category(client, make_account, make_place):
    moderator = await make_account(Role.moderator)
    created = await client.post(
        "/categories", json={"slug": "test_food", "name": "Гастрономия"}, headers=moderator.headers
    )
    place_id = await make_place("Рыбная биржа", *CATHEDRAL, category="test_food", wikidata_id="Q1")
    await client.delete(f"/places/{place_id}", headers=moderator.headers)

    url = f"/categories/{created.json()['id']}"
    assert (await client.delete(url, headers=moderator.headers)).status_code == 204
    assert (await stored_place(place_id)).category.slug == "sight"


async def test_deleted_category_leaves_interests(client, make_account):
    moderator = await make_account(Role.moderator)
    created = await client.post(
        "/categories", json={"slug": "test_food", "name": "Гастрономия"}, headers=moderator.headers
    )
    user = await make_account(interests=["park", "test_food", "museum"])
    other = await make_account(interests=["castle"])

    url = f"/categories/{created.json()['id']}"
    assert (await client.delete(url, headers=moderator.headers)).status_code == 204
    interests = (await client.get("/users/me", headers=user.headers)).json()["interests"]
    assert interests == ["park", "museum"]
    saved = await client.patch("/users/me", json={"interests": interests}, headers=user.headers)
    assert saved.status_code == 200
    assert (await client.get("/users/me", headers=other.headers)).json()["interests"] == ["castle"]


async def test_null_clears_only_optional_fields(client, make_account, make_place):
    moderator = await make_account(Role.moderator)
    url = f"/places/{await make_place('Музей янтаря', *AMBER_MUSEUM, images=['/media/a.jpg'], city='Город')}"
    for field in ("name", "category", "lat", "lon", "popularity", "is_published"):
        refused = await client.patch(url, json={field: None}, headers=moderator.headers)
        assert refused.status_code == 422, field
        assert refused.json()["detail"][0]["loc"] == ["body", field]

    cleared = await client.patch(url, json={"images": None, "city": None}, headers=moderator.headers)
    assert cleared.status_code == 200
    assert (cleared.json()["images"], cleared.json()["city"]) == ([], None)
    # В базе тоже список: JSON null ответ скрыл бы, а запросы к столбцу на нём падают.
    assert (await stored_place(url.removeprefix("/places/"))).images == []
    assert (await client.get("/places")).json()["items"][0]["images"] == []

    category = (await client.get("/categories")).json()[0]
    for field in ("name", "default_visit_min", "group", "sort_order"):
        refused = await client.patch(
            f"/categories/{category['id']}", json={field: None}, headers=moderator.headers
        )
        assert refused.status_code == 422, field


async def test_place_with_null_images_does_not_break_the_catalog(client, make_account, make_place):
    owner = await make_account()
    # Так место портила правка с images = null.
    place_id = await make_place("Музей янтаря", *AMBER_MUSEUM, images=JSON.NULL)
    trip, item = trip_with(place_id)

    assert (await client.get("/places")).json()["items"][0]["images"] == []
    assert (await client.get(f"/places/{place_id}")).status_code == 200
    assert (await synced(client, owner, trips=[trip], items=[item]))["places"][0]["images"] == []
    async with get_sessionmaker()() as session:
        assert await referenced_media(session) == set()


@pytest.mark.parametrize("bad", [r"\u0000", r"\ud800"])
async def test_unstorable_characters_are_refused(client, make_account, make_place, bad):
    admin = await make_account(Role.admin)
    place_id = await make_place("Музей янтаря", *AMBER_MUSEUM)
    category_id = (await client.get("/categories")).json()[0]["id"]
    text = f'"текст{bad}"'
    place = {"category": '"museum"', "lat": "54.7", "lon": "20.5", "name": '"Музей"'}
    requests = [
        *(
            ("PATCH", f"/places/{place_id}", {field: text})
            for field in ("name", "description", "address", "city", "image_url", "category")
        ),
        ("PATCH", f"/places/{place_id}", {"images": f"[{text}]"}),
        ("POST", "/places", place | {"name": text}),
        ("POST", "/places", place | {"images": f"[{text}]"}),
        ("PATCH", f"/categories/{category_id}", {"name": text}),
        ("PATCH", "/users/me", {"display_name": text}),
        ("PATCH", "/users/me", {"interests": f"[{text}]"}),
        ("PUT", "/devices", {"token": text, "platform": '"android"', "timezone": '"UTC"'}),
    ]
    headers = {**admin.headers, "Content-Type": "application/json"}
    for method, url, fields in requests:
        # Тело собирается вручную: httpx половину суррогатной пары не запишет.
        body = "{" + ", ".join(f'"{name}": {value}' for name, value in fields.items()) + "}"
        response = await client.request(method, url, content=body.encode(), headers=headers)
        assert response.status_code == 422, (method, url, fields)
    login = f'{{"email": "{admin.email}", "password": {text}}}'
    refused = await client.post("/auth/login", content=login.encode(), headers=headers)
    assert refused.status_code == 401


async def test_unstorable_characters_in_search(client, make_account):
    admin = await make_account(Role.admin)
    for url in ("/places?q=%00", "/places?city=%00", "/places?categories=%00", "/admin/users?q=%00"):
        assert (await client.get(url, headers=admin.headers)).status_code == 422, url
    assert (await client.delete("/devices?token=%00", headers=admin.headers)).status_code == 422
    # Недописанный символ в адресе заменяется знаком замены, и искать его можно.
    assert (await client.get("/places?q=%ED%A0%80")).status_code == 200


@pytest.mark.parametrize("bad", [r"\u0000", r"\ud800"])
@pytest.mark.parametrize(
    ("url", "body"),
    [
        ("/recommendations/plan", '{"start": {"lat": 54.7, "lon": 20.5}, "days": 1, "interests": [%s]}'),
        (
            "/recommendations/trip-plan",
            '{"destinations": [{"name": "Город", "lat": 54.7, "lon": 20.5, "radius_km": 5, "days": 1}],'
            ' "interests": [%s]}',
        ),
        (
            "/recommendations/trip-plan",
            '{"destinations": [{"name": %s, "lat": 1, "lon": 1, "radius_km": 5, "days": 1}]}',
        ),
        ("/areas", '{"lat": 54.7, "lon": 20.5, "name": %s}'),
    ],
)
async def test_unstorable_characters_in_planning(client, url, body, bad):
    content = (body % f'"a{bad}"').encode()
    response = await client.post(url, content=content, headers={"Content-Type": "application/json"})
    assert response.status_code == 422, response.text


async def test_numbers_beyond_the_database_range(client, make_account):
    admin = await make_account(Role.admin)
    area = uuid.uuid4()
    for url in ("/places", f"/areas/{area}/hotels", "/admin/users"):
        for offset in (2**31, 10**30):
            response = await client.get(url, params={"offset": offset}, headers=admin.headers)
            assert response.status_code == 422, (url, offset)
    for url in ("/places", "/admin/users"):
        response = await client.get(url, params={"offset": 2**31 - 1}, headers=admin.headers)
        assert response.status_code == 200, url

    def category(slug: str, **extra) -> dict:
        return {"slug": slug, "name": "Проверка", **extra}

    for order in (2**31, -(10**30)):
        body = category("test_far", sort_order=order)
        refused = await client.post("/categories", json=body, headers=admin.headers)
        assert refused.status_code == 422
    last = category("test_last", sort_order=2**31 - 1)
    created = await client.post("/categories", json=last, headers=admin.headers)
    assert created.status_code == 201
    url = f"/categories/{created.json()['id']}"
    moved = await client.patch(url, json={"sort_order": 2**31}, headers=admin.headers)
    assert moved.status_code == 422
    # Следующему номеру места уже нет, но категория всё равно создаётся.
    after = await client.post("/categories", json=category("test_next"), headers=admin.headers)
    assert after.status_code == 201


async def test_category_number_beyond_the_database_range(client, make_account):
    moderator = await make_account(Role.moderator)
    for number in (2**31, 10**30, -(2**31) - 1):
        url = f"/categories/{number}"
        renamed = await client.patch(url, json={"name": "Проверка"}, headers=moderator.headers)
        assert renamed.status_code == 422
        assert (await client.delete(url, headers=moderator.headers)).status_code == 422
    assert (await client.delete("/categories/2147483647", headers=moderator.headers)).status_code == 404


async def test_search_takes_special_characters_literally(client, make_account, make_place):
    await make_place("Скидка 50% \\ день_ночь", *CATHEDRAL, city="Го_род\\")
    await make_place("Скидка 500 день-ночь", *AMBER_MUSEUM, city="Город", description="Без знаков")

    async def found(**params) -> int:
        response = await client.get("/places", params=params)
        assert response.status_code == 200, params
        return response.json()["total"]

    for q in ("50%", "\\", "день_ночь", "%", "_"):
        assert await found(q=q) == 1, q
    assert await found(q="скидка") == 2
    assert await found(city="го_РОД\\") == 1
    assert await found(city="город") == 1
    for city in ("\\", "%", "Го%", "_____"):
        assert await found(city=city) == 0, city

    admin = await make_account(Role.admin)
    for q, total in (("%", 0), ("_", 0), ("\\", 0), ("EXAMPLE.com", 1)):
        listed = await client.get("/admin/users", params={"q": q}, headers=admin.headers)
        assert listed.status_code == 200 and len(listed.json()) == total, q
