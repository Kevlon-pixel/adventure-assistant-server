"""Ответ 422 на неверный запрос: приложение разбирает его, поэтому форма не меняется."""

import json

import pytest


async def post_raw(client, account, content: str | bytes, content_type: str = "application/json"):
    # Тело передаётся готовым текстом: httpx сам не запишет в JSON ни NaN, ни половину суррогатной пары.
    headers = {**account.headers, "Content-Type": content_type}
    return await client.post("/sync", content=content, headers=headers)


@pytest.mark.parametrize(
    ("body", "loc", "shown"),
    [
        ('{"cursor": 1e400}', ["body", "cursor"], None),
        ('{"cursor": NaN}', ["body", "cursor"], None),
        ('{"cursor": Infinity}', ["body", "cursor"], None),
        ('{"cursor": -Infinity}', ["body", "cursor"], None),
        (r'{"cursor": "a\ud800"}', ["body", "cursor"], "a?"),
        ('{"trips": [{"id": NaN}]}', ["body", "trips", 0, "id"], None),
        (r'{"trips": [{"id": "a\ud800"}]}', ["body", "trips", 0, "id"], "a?"),
        # Строка без id возвращается в ошибке целиком, вместе с соседними полями и ключами.
        (
            r'{"items": [{"custom_lat": NaN, "position": 1, "\ud800": ["\ud800", 1e400]}]}',
            ["body", "items", 0, "id"],
            {"custom_lat": None, "position": 1, "?": ["?", None]},
        ),
    ],
)
async def test_unprintable_input_is_still_reported(client, make_account, body, loc, shown):
    response = await post_raw(client, await make_account(), body)
    assert response.status_code == 422
    assert response.json().keys() == {"detail"}
    errors = {tuple(e["loc"]): e for e in response.json()["detail"]}
    error = errors[tuple(loc)]
    assert {"type", "loc", "msg", "input"} <= error.keys()
    assert error["input"] == shown


async def test_deeply_nested_input_is_still_reported(client, make_account):
    response = await post_raw(client, await make_account(), '{"cursor": ' + "[" * 2000 + "]" * 2000 + "}")
    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["body", "cursor"]


async def test_binary_body_is_still_reported(client, make_account):
    response = await post_raw(client, await make_account(), b"\xff", "text/plain")
    assert response.status_code == 422
    assert response.json()["detail"][0]["input"] == "\ufffd"


async def test_ordinary_validation_error_is_unchanged(client, make_account):
    body = {"cursor": -1, "trips": [{"title": "Поездка"}]}
    response = await post_raw(client, await make_account(), json.dumps({**body, "items": 5}))
    assert response.status_code == 422
    assert response.headers["content-type"] == "application/json"
    missing = {"type": "missing", "msg": "Field required", "input": {"title": "Поездка"}}
    assert response.json() == {
        "detail": [
            {
                "type": "greater_than_equal",
                "loc": ["body", "cursor"],
                "msg": "Input should be greater than or equal to 0",
                "input": -1,
                "ctx": {"ge": 0},
            },
            *(
                {**missing, "loc": ["body", "trips", 0, field]}
                for field in ("id", "start_date", "end_date", "updated_at")
            ),
            {
                "type": "list_type",
                "loc": ["body", "items"],
                "msg": "Input should be a valid list",
                "input": 5,
            },
        ]
    }
