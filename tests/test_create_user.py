"""Создание пользователя из командной строки."""

import pytest

from app.core.db import get_sessionmaker
from app.models import Role, User
from scripts.create_user import checked_email, create_or_update


@pytest.mark.parametrize("email", ["admin@localhost", "admin", "admin@", "a b@example.com"])
def test_email_the_api_would_refuse_is_refused(email):
    with pytest.raises(SystemExit):
        checked_email(email)


def test_email_is_stored_as_the_api_stores_it():
    assert checked_email("Admin@Example.com") == "admin@example.com"


async def test_existing_wrong_email_does_not_hide_the_user_list(client, make_account):
    admin = await make_account(Role.admin)
    # Так пользователя заводил прежний скрипт.
    async with get_sessionmaker()() as session:
        session.add(User(email="admin@localhost", password_hash="x", display_name="Старый"))
        await session.commit()
    listed = await client.get("/admin/users", headers=admin.headers)
    assert listed.status_code == 200
    assert {u["email"] for u in listed.json()} == {admin.email, "admin@localhost"}


async def test_new_password_ends_previous_sessions(client, make_account):
    account, other = await make_account(), await make_account()

    # Без нового пароля меняется только роль: входы остаются.
    await create_or_update(account.email, Role.moderator, "Тест", None)
    kept = await client.post("/auth/refresh", json={"refresh_token": account.refresh})
    assert kept.status_code == 200

    await create_or_update(account.email, Role.moderator, "Тест", "new-password")
    ended = await client.post("/auth/refresh", json={"refresh_token": account.refresh})
    assert ended.status_code == 401
    untouched = await client.post("/auth/refresh", json={"refresh_token": other.refresh})
    assert untouched.status_code == 200
    login = await client.post("/auth/login", json={"email": account.email, "password": "new-password"})
    assert login.status_code == 200
