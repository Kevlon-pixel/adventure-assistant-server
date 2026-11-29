"""Входы и выход: отзыв токена обновления, ограничение частоты, запуск с открытым секретом."""

import uuid

import pytest
from pydantic import ValidationError

from app.core.config import DEV_JWT_SECRET, Settings, get_settings
from app.core.security import create_token


async def refresh(client, token: str):
    return await client.post("/auth/refresh", json={"refresh_token": token})


async def test_refresh_keeps_working_until_logout(client, make_account):
    account = await make_account()

    # Обмен можно повторять: ответ мог не дойти до устройства, и оно пришлёт тот же токен снова.
    first = await refresh(client, account.refresh)
    again = await refresh(client, account.refresh)
    assert first.status_code == again.status_code == 200
    renewed = first.json()["refresh_token"]
    me = await client.get("/users/me", headers={"Authorization": f"Bearer {first.json()['access_token']}"})
    assert me.json()["id"] == account.id

    assert (await client.post("/auth/logout", json={"refresh_token": renewed})).status_code == 204

    # После выхода не действует ни новый токен обновления, ни прежний: вход завершён целиком.
    assert (await refresh(client, renewed)).status_code == 401
    assert (await refresh(client, account.refresh)).status_code == 401
    # Повторный выход — не ошибка: устройство могло не получить ответ на первый.
    assert (await client.post("/auth/logout", json={"refresh_token": renewed})).status_code == 204


async def test_logout_ends_only_this_device(client, make_account):
    account = await make_account()
    other_device = await client.post(
        "/auth/login", json={"email": account.email, "password": "correct-horse"}
    )
    other_refresh = other_device.json()["tokens"]["refresh_token"]

    await client.post("/auth/logout", json={"refresh_token": account.refresh})

    assert (await refresh(client, account.refresh)).status_code == 401
    assert (await refresh(client, other_refresh)).status_code == 200


async def test_token_without_a_session_is_refused(client, make_account):
    account = await make_account()
    # Подпись верная, но входа за токеном нет: так выглядят токены, выпущенные до появления
    # отзыва, и токены с выдуманным входом.
    legacy = create_token(uuid.UUID(account.id), "refresh")
    forged = create_token(uuid.UUID(account.id), "refresh", uuid.uuid4())
    assert (await refresh(client, legacy)).status_code == 401
    assert (await refresh(client, forged)).status_code == 401
    # Токен доступа токеном обновления не служит.
    assert (await refresh(client, account.access)).status_code == 401


async def test_login_attempts_are_limited(client, make_account, monkeypatch):
    account = await make_account()
    monkeypatch.setattr(get_settings(), "auth_rate_limit_per_min", 3)
    wrong = {"email": account.email, "password": "wrong-password"}

    statuses = [(await client.post("/auth/login", json=wrong)).status_code for _ in range(5)]

    assert statuses == [401, 401, 401, 429, 429]
    blocked = await client.post("/auth/login", json=wrong)
    assert blocked.headers["retry-after"] == "60"
    # Ограничение не различает верный и неверный пароль: иначе перебор был бы возможен.
    right = {"email": account.email, "password": "correct-horse"}
    assert (await client.post("/auth/login", json=right)).status_code == 429
    # Остальной API под ограничение не попадает.
    assert (await client.get("/users/me", headers=account.headers)).status_code == 200


async def test_guest_requests_are_limited_but_signed_in_are_not(client, make_account, monkeypatch):
    account = await make_account()
    monkeypatch.setattr(get_settings(), "guest_rate_limit_per_min", 2)
    body = {"points": [{"lat": 54.7065, "lon": 20.512}, {"lat": 54.722, "lon": 20.5235}]}

    guest = [(await client.post("/routes", json=body)).status_code for _ in range(4)]
    assert guest == [200, 200, 429, 429]
    # Вошедшего ограничение для гостей не касается, каталог под него не попадает.
    signed = [
        (await client.post("/routes", json=body, headers=account.headers)).status_code for _ in range(4)
    ]
    assert signed == [200] * 4
    assert (await client.get("/categories")).status_code == 200


def test_production_refuses_the_public_secret():
    with pytest.raises(ValidationError):
        Settings(environment="production", jwt_secret=DEV_JWT_SECRET)
    assert Settings(environment="production", jwt_secret="x" * 40).environment == "production"
    # В разработке открытый секрет допустим.
    assert Settings(environment="development", jwt_secret=DEV_JWT_SECRET).jwt_secret == DEV_JWT_SECRET
