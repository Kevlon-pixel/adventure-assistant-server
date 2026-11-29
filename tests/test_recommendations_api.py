import io

from PIL import Image

START = {"lat": 54.7065, "lon": 20.5120}


async def seed_city(make_place) -> None:
    await make_place("Кафедральный собор", 54.7065, 20.5120, category="religion", popularity=0.9)
    await make_place("Музей янтаря", 54.7220, 20.5226, category="museum", popularity=0.8)
    await make_place("Музей Мирового океана", 54.7063, 20.4995, category="museum", popularity=0.9)
    await make_place("Рыбная деревня", 54.7052, 20.5180, category="architecture", popularity=0.7)
    await make_place("Парк «Южный»", 54.6950, 20.5080, category="park", popularity=0.4)
    await make_place("Променад Светлогорска", 54.9439, 20.1514, category="viewpoint", popularity=0.8)
    await make_place("Скрытый музей", 54.7070, 20.5130, category="museum", popularity=1.0, is_published=False)


async def test_plan_respects_interests_and_reach(client, make_account, make_place):
    await seed_city(make_place)
    account = await make_account(interests=["museum"])

    response = await client.post(
        "/recommendations/plan",
        json={"start": START, "days": 2, "day_start": "09:00"},
        headers=account.headers,
    )
    assert response.status_code == 200, response.text
    plan = response.json()
    assert [day["day_index"] for day in plan["days"]] == [0, 1]

    stops = [stop for day in plan["days"] for stop in day["stops"]]
    names = [stop["place"]["name"] for stop in stops]
    assert len(names) == len(set(names))
    # Пешком до Светлогорска не дойти; неопубликованное место не предлагается.
    assert "Променад Светлогорска" not in names
    assert "Скрытый музей" not in names
    # Интерес пользователя — музеи: оба попадают в первый день.
    first_day = [stop["place"]["name"] for stop in plan["days"][0]["stops"]]
    assert {"Музей янтаря", "Музей Мирового океана"} <= set(first_day)
    assert plan["days"][0]["stops"][0]["start_time"] >= "09:00:00"


async def test_plan_by_car_reaches_the_coast_and_honours_exclusions(client, make_account, make_place):
    await seed_city(make_place)
    account = await make_account()
    body = {"start": START, "days": 2, "profile": "car", "interests": ["viewpoint"]}

    plan = (await client.post("/recommendations/plan", json=body, headers=account.headers)).json()
    stops = [stop for day in plan["days"] for stop in day["stops"]]
    coast = next(stop for stop in stops if stop["place"]["name"] == "Променад Светлогорска")

    excluded = (
        await client.post(
            "/recommendations/plan",
            json={**body, "exclude_place_ids": [coast["place"]["id"]]},
            headers=account.headers,
        )
    ).json()
    names = [stop["place"]["name"] for day in excluded["days"] for stop in day["stops"]]
    assert "Променад Светлогорска" not in names


async def test_guest_gets_a_plan_by_requested_interests(client, make_place):
    """Гость пользуется приложением без входа: интересы приходят в запросе, профиля у него нет."""
    await seed_city(make_place)
    body = {"start": START, "days": 1, "pace": "relaxed", "interests": ["park"]}
    response = await client.post("/recommendations/plan", json=body)
    assert response.status_code == 200
    names = [stop["place"]["name"] for stop in response.json()["days"][0]["stops"]]
    assert "Парк «Южный»" in names
    # Без интересов план гостю всё равно строится — по известности мест.
    plain = await client.post("/recommendations/plan", json={"start": START, "days": 1})
    assert plain.status_code == 200 and plain.json()["days"][0]["stops"]


async def test_plan_validation(client, make_account):
    account = await make_account()
    too_long = await client.post(
        "/recommendations/plan", json={"start": START, "days": 99}, headers=account.headers
    )
    assert too_long.status_code == 422
    # Мест поблизости нет — дни возвращаются пустыми, а не ошибкой.
    empty = await client.post(
        "/recommendations/plan", json={"start": START, "days": 1}, headers=account.headers
    )
    assert empty.json()["days"] == [{"day_index": 0, "stops": [], "distance_m": 0.0, "duration_min": 0}]


async def test_nearby_recommendations_follow_interests(client, make_account, make_place):
    await seed_city(make_place)
    park_lover = await make_account(interests=["park"])
    response = await client.get(
        "/recommendations/places", params={**START, "radius_km": 10}, headers=park_lover.headers
    )
    assert response.status_code == 200
    places = response.json()
    assert places[0]["name"] == "Парк «Южный»"
    assert all(p["distance_m"] <= 10_000 for p in places)
    assert "Скрытый музей" not in [p["name"] for p in places]


def png_bytes(size=(3000, 1500)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", size, (200, 120, 40)).save(buffer, format="PNG")
    return buffer.getvalue()


async def test_image_upload(client, make_account):
    account = await make_account()
    files = {"file": ("photo.png", png_bytes(), "image/png")}
    assert (await client.post("/uploads/images", files=files)).status_code == 401

    uploaded = await client.post("/uploads/images", files=files, headers=account.headers)
    assert uploaded.status_code == 201, uploaded.text
    url = uploaded.json()["url"]
    assert url.startswith(f"/media/{account.id}/") and url.endswith(".jpg")

    # Файл раздаётся сервером, перекодирован в JPEG и уменьшен до лимита по длинной стороне.
    served = await client.get(f"http://test{url}", headers=account.headers)
    assert served.status_code == 200
    # Без входа изображение не отдаётся, даже если ссылка известна.
    assert (await client.get(f"http://test{url}")).status_code == 401
    image = Image.open(io.BytesIO(served.content))
    assert image.format == "JPEG"
    assert image.size == (2048, 1024)


async def test_upload_rejects_non_images(client, make_account):
    account = await make_account()
    files = {"file": ("notes.png", b"definitely not an image", "image/png")}
    response = await client.post("/uploads/images", files=files, headers=account.headers)
    assert response.status_code == 415
