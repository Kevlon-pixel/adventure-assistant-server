from app.models import Role


async def test_register_login_and_profile(client):
    payload = {"email": "Anna@Example.com", "password": "correct-horse", "display_name": " Анна "}
    registered = await client.post("/auth/register", json=payload)
    assert registered.status_code == 201
    user = registered.json()["user"]
    assert user["email"] == "anna@example.com"
    assert user["display_name"] == "Анна"
    assert user["role"] == "user"

    login = await client.post("/auth/login", json={"email": "anna@example.com", "password": "correct-horse"})
    assert login.status_code == 200
    access = login.json()["tokens"]["access_token"]

    me = await client.get("/users/me", headers={"Authorization": f"Bearer {access}"})
    assert me.status_code == 200
    assert me.json()["id"] == user["id"]


async def test_duplicate_email_is_rejected(client):
    payload = {"email": "dup@example.com", "password": "correct-horse", "display_name": "A"}
    assert (await client.post("/auth/register", json=payload)).status_code == 201
    payload["email"] = "DUP@example.com"
    assert (await client.post("/auth/register", json=payload)).status_code == 409


async def test_short_password_is_rejected(client):
    response = await client.post(
        "/auth/register", json={"email": "a@example.com", "password": "short", "display_name": "A"}
    )
    assert response.status_code == 422


async def test_wrong_credentials(client, make_account):
    account = await make_account()
    wrong_password = await client.post("/auth/login", json={"email": account.email, "password": "nope-nope"})
    unknown_email = await client.post(
        "/auth/login", json={"email": "ghost@example.com", "password": "correct-horse"}
    )
    assert wrong_password.status_code == unknown_email.status_code == 401
    assert wrong_password.json() == unknown_email.json()


async def test_protected_endpoint_requires_token(client):
    assert (await client.get("/users/me")).status_code == 401
    assert (await client.get("/users/me", headers={"Authorization": "Bearer garbage"})).status_code == 401


async def test_refresh_token_flow(client, make_account):
    account = await make_account()
    refreshed = await client.post("/auth/refresh", json={"refresh_token": account.refresh})
    assert refreshed.status_code == 200
    new_access = refreshed.json()["access_token"]
    assert (
        await client.get("/users/me", headers={"Authorization": f"Bearer {new_access}"})
    ).status_code == 200

    # Токены не взаимозаменяемы: refresh не открывает API, access не обновляет сессию.
    assert (
        await client.get("/users/me", headers={"Authorization": f"Bearer {account.refresh}"})
    ).status_code == 401
    assert (await client.post("/auth/refresh", json={"refresh_token": account.access})).status_code == 401


async def test_update_profile_and_interests(client, make_account):
    account = await make_account()
    updated = await client.patch(
        "/users/me",
        json={"display_name": "Новое имя", "interests": ["museum", "park", "museum"]},
        headers=account.headers,
    )
    assert updated.status_code == 200
    assert updated.json()["display_name"] == "Новое имя"
    assert updated.json()["interests"] == ["museum", "park"]

    unknown = await client.patch("/users/me", json={"interests": ["no_such"]}, headers=account.headers)
    assert unknown.status_code == 422


async def test_admin_manages_roles(client, make_account):
    admin = await make_account(Role.admin)
    user = await make_account()

    assert (await client.get("/admin/users", headers=user.headers)).status_code == 403
    listed = await client.get("/admin/users", headers=admin.headers)
    assert {u["id"] for u in listed.json()} == {admin.id, user.id}

    promoted = await client.patch(
        f"/admin/users/{user.id}/role", json={"role": "moderator"}, headers=admin.headers
    )
    assert promoted.status_code == 200
    assert promoted.json()["role"] == "moderator"

    # Модератор не управляет ролями, а администратор не может снять роль с себя.
    assert (
        await client.patch(f"/admin/users/{admin.id}/role", json={"role": "user"}, headers=user.headers)
    ).status_code == 403
    assert (
        await client.patch(f"/admin/users/{admin.id}/role", json={"role": "user"}, headers=admin.headers)
    ).status_code == 409
