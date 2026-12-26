"""Адреса, где вход необязателен: без токена ответ как гостю, с недействующим — отказ 401.
Молчаливый ответ «как гостю» скрыл бы от приложения, что токен пора обновить."""

import uuid

import pytest
from sqlalchemy import delete

from app.core.cache import get_cache
from app.core.config import get_settings
from app.core.db import get_engine, get_sessionmaker
from app.core.security import create_token
from app.models import Role, User
from tests.test_storage import upload

START = {"lat": 54.7065, "lon": 20.512}
POINTS = [START, {"lat": 54.722, "lon": 20.5235}]

BAD_AUTH = [
    "expired",
    "tampered",
    "revoked",
    "refresh_as_access",
    "unknown_user",
    "deleted_user",
    "garbage",
    "empty_token",
    "empty_header",
    "other_scheme",
]


async def bad_headers(kind: str, client, make_account, monkeypatch) -> dict[str, str]:
    """Заголовок с токеном, который был или выглядит настоящим, но не действует."""
    account = await make_account(Role.moderator)
    match kind:
        case "expired":
            with monkeypatch.context() as patch:
                patch.setattr(get_settings(), "access_ttl_min", -1)
                value = f"Bearer {create_token(uuid.UUID(account.id), 'access')}"
        case "tampered":
            head, payload, signature = account.access.split(".")
            flipped = "A" if signature[0] != "A" else "B"
            value = f"Bearer {head}.{payload}.{flipped}{signature[1:]}"
        case "revoked":
            await client.post("/auth/logout", json={"refresh_token": account.refresh})
            value = f"Bearer {account.refresh}"
        case "refresh_as_access":
            value = f"Bearer {account.refresh}"
        case "unknown_user":
            value = f"Bearer {create_token(uuid.uuid4(), 'access')}"
        case "deleted_user":
            async with get_sessionmaker()() as session:
                await session.execute(delete(User).where(User.id == uuid.UUID(account.id)))
                await session.commit()
            value = f"Bearer {account.access}"
        case "garbage":
            value = "Bearer garbage"
        case "empty_token":
            value = "Bearer "
        case "empty_header":
            value = ""
        case "other_scheme":
            value = f"Token {account.access}"
    return {"Authorization": value}


@pytest.mark.parametrize("kind", BAD_AUTH)
async def test_bad_token_is_refused_where_login_is_optional(
    client, make_account, make_place, monkeypatch, kind
):
    editor = await make_account(Role.moderator)
    photo = await upload(client, editor)
    shown = await make_place("Музей янтаря", 54.722, 20.5235, image_url=photo)
    hidden = await make_place("Черновик", 54.72, 20.52, is_published=False)
    headers = await bad_headers(kind, client, make_account, monkeypatch)

    # Образец — ответ адреса, где вход обязателен.
    required = await client.get("/users/me", headers=headers)
    assert required.status_code == 401

    responses = {
        "places": await client.get("/places", headers=headers),
        "drafts": await client.get("/places", params={"include_unpublished": True}, headers=headers),
        "place": await client.get(f"/places/{shown}", headers=headers),
        "hidden place": await client.get(f"/places/{hidden}", headers=headers),
        "route": await client.post("/routes", json={"points": POINTS}, headers=headers),
        "plan": await client.post("/recommendations/plan", json={"start": START, "days": 1}, headers=headers),
        "catalog photo": await client.get(f"http://test{photo}", headers=headers),
    }
    assert {name: r.status_code for name, r in responses.items()} == dict.fromkeys(responses, 401)
    for response in responses.values():
        assert response.json() == required.json()
        assert response.headers["www-authenticate"] == required.headers["www-authenticate"]


async def test_guest_and_valid_token_are_served_as_before(client, make_account, make_place):
    moderator = await make_account(Role.moderator)
    photo, hidden_photo = await upload(client, moderator), await upload(client, moderator)
    shown = await make_place("Музей янтаря", 54.722, 20.5235, image_url=photo)
    hidden = await make_place("Черновик", 54.72, 20.52, image_url=hidden_photo, is_published=False)

    async def look(headers: dict[str, str]) -> dict[str, int]:
        drafts = await client.get("/places", params={"include_unpublished": True}, headers=headers)
        assert drafts.status_code == 200
        plan = {"start": START, "days": 1}
        return {
            "total": drafts.json()["total"],
            "place": (await client.get(f"/places/{shown}", headers=headers)).status_code,
            "hidden place": (await client.get(f"/places/{hidden}", headers=headers)).status_code,
            "route": (await client.post("/routes", json={"points": POINTS}, headers=headers)).status_code,
            "plan": (await client.post("/recommendations/plan", json=plan, headers=headers)).status_code,
            "photo": (await client.get(f"http://test{photo}", headers=headers)).status_code,
            "hidden photo": (await client.get(f"http://test{hidden_photo}", headers=headers)).status_code,
        }

    served = {"place": 200, "route": 200, "plan": 200, "photo": 200}
    assert await look({}) == {**served, "total": 1, "hidden place": 404, "hidden photo": 401}
    assert await look(moderator.headers) == {
        **served,
        "total": 2,
        "hidden place": 200,
        "hidden photo": 200,
    }


@pytest.mark.parametrize(
    ("path", "body"),
    [("/routes", {"points": POINTS}), ("/recommendations/plan", {"start": START, "days": 1})],
)
async def test_bad_token_does_not_bypass_guest_limit(client, make_account, monkeypatch, path, body):
    account = await make_account()
    monkeypatch.setattr(get_settings(), "guest_rate_limit_per_min", 2)
    bad = {"Authorization": "Bearer garbage"}

    statuses = [(await client.post(path, json=body, headers=bad)).status_code for _ in range(3)]

    assert statuses == [401, 401, 429]
    # Счётчик общий с гостевым: чередуя запросы с токеном и без, предел не удвоить.
    assert (await client.post(path, json=body)).status_code == 429
    assert (await client.post(path, json=body, headers=account.headers)).status_code == 200


async def test_guest_limit_does_not_hold_a_connection(client, make_account, monkeypatch):
    account = await make_account()
    async with get_sessionmaker()() as session:
        await session.execute(delete(User).where(User.id == uuid.UUID(account.id)))
        await session.commit()
    monkeypatch.setattr(get_settings(), "guest_rate_limit_per_min", 5)
    busy = []

    async def hit(key: str, window_s: int) -> int:
        busy.append(get_engine().pool.checkedout())
        return 1

    monkeypatch.setattr(get_cache(), "hit", hit)
    # Токен ещё действует, а пользователя уже нет.
    response = await client.post("/routes", json={"points": POINTS}, headers=account.headers)
    assert response.status_code == 401
    assert busy == [0]
