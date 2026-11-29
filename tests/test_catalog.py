from app.models import Role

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
