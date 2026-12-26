"""Как разбираются ответы Firebase."""

import asyncio
import json

import httpx
import pytest

from app.services.push import FcmSender, SendResult

FCM_ERROR = "type.googleapis.com/google.firebase.fcm.v1.FcmError"
BAD_REQUEST = "type.googleapis.com/google.rpc.BadRequest"


def invalid_argument(message: str, *details: dict) -> dict:
    code = {"@type": FCM_ERROR, "errorCode": "INVALID_ARGUMENT"}
    return {
        "error": {
            "code": 400,
            "message": message,
            "status": "INVALID_ARGUMENT",
            "details": [code, *details],
        }
    }


def violation(field: str, description: str) -> dict:
    return {"@type": BAD_REQUEST, "fieldViolations": [{"field": field, "description": description}]}


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (200, {"name": "projects/p/messages/1"}, SendResult.sent),
        (
            404,
            {
                "error": {
                    "code": 404,
                    "message": "Requested entity was not found.",
                    "status": "NOT_FOUND",
                    "details": [{"@type": FCM_ERROR, "errorCode": "UNREGISTERED"}],
                }
            },
            SendResult.unregistered,
        ),
        # О токене в ответе ни слова: нет проекта либо ответил не Firebase.
        (
            404,
            {"error": {"code": 404, "message": "Project not found: p", "status": "NOT_FOUND"}},
            SendResult.failed,
        ),
        (404, "<html>404 Not Found</html>", SendResult.failed),
        (400, "<html>400 Bad Request</html>", SendResult.failed),
        (
            400,
            invalid_argument("The registration token is not a valid FCM registration token"),
            SendResult.unregistered,
        ),
        (
            400,
            invalid_argument(
                "Request contains an invalid argument.",
                violation("message.token", "Invalid registration token"),
            ),
            SendResult.unregistered,
        ),
        # Ошибка в самом сообщении: устройство ни при чём.
        (
            400,
            invalid_argument("Invalid data payload key", violation("message.data[0].key", "Invalid")),
            SendResult.rejected,
        ),
        (400, invalid_argument("Android message is too big"), SendResult.rejected),
        (400, ["unexpected"], SendResult.failed),
        (503, {}, SendResult.failed),
    ],
)
async def test_answers(status, body, expected):
    transport = httpx.MockTransport(lambda _: httpx.Response(status, json=body))
    async with httpx.AsyncClient(transport=transport) as http:
        sender = FcmSender({"project_id": "p"}, http)
        sender._access_token, sender._expires_at = "token", float("inf")
        assert await sender.send("device", {"type": "item_reminder"}, 60) is expected


async def test_unexplained_refusals_are_repeated_less_and_less_often(monkeypatch):
    clock = 1_000_000.0
    monkeypatch.setattr("app.services.push.time.time", lambda: clock)
    status, asked = 404, []

    def answer(_: httpx.Request) -> httpx.Response:
        asked.append(clock)
        return httpx.Response(status, text="Not Found")

    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as http:
        sender = FcmSender({"project_id": "p"}, http)
        sender._access_token, sender._expires_at = "token", float("inf")
        # Сутки проверок раз в минуту; событие ещё далеко.
        for _ in range(24 * 60):
            assert await sender.send("device", {}, 2 * 24 * 3600) is SendResult.failed
            clock += 60
        assert len(asked) < 60
        assert max(b - a for a, b in zip(asked, asked[1:], strict=False)) <= 1860

        # Firebase снова отвечает — отправка возобновляется, а следующая пауза опять короткая.
        status, clock = 200, clock + 1800
        assert await sender.send("device", {}, 60) is SendResult.sent
        assert await sender.send("device", {}, 60) is SendResult.sent
        status = 404
        assert await sender.send("device", {}, 60) is SendResult.failed
        status, clock = 200, clock + 60
        assert await sender.send("device", {}, 60) is SendResult.sent


class Firebase:
    """Отвечает по токену: исправному устройству — 200, остальным — необъяснённым отказом."""

    def __init__(self, monkeypatch) -> None:
        self.clock = 1_000_000.0
        self.broken: set[str] = set()
        self.asked: list[tuple[float, str]] = []
        monkeypatch.setattr("app.services.push.time.time", lambda: self.clock)

    async def answer(self, request: httpx.Request) -> httpx.Response:
        token = json.loads(request.content)["message"]["token"]
        self.asked.append((self.clock, token))
        # Остальные отправки успевают начаться, пока идёт ответ.
        await asyncio.sleep(0.01)
        return httpx.Response(404 if token in self.broken else 200, text="Not Found")

    def times(self, token: str) -> list[float]:
        return [moment for moment, asked in self.asked if asked == token]


@pytest.fixture
def firebase(monkeypatch) -> Firebase:
    return Firebase(monkeypatch)


@pytest.fixture
async def sender(firebase):
    async with httpx.AsyncClient(transport=httpx.MockTransport(firebase.answer)) as http:
        sender = FcmSender({"project_id": "p"}, http)
        sender._access_token, sender._expires_at = "token", float("inf")
        yield sender


FAR = 24 * 3600


async def test_one_broken_device_does_not_delay_the_others(firebase, sender):
    firebase.broken = {"broken"}
    for minute in range(12 * 60):
        assert await sender.send("broken", {}, FAR) is SendResult.failed
        # Исправному устройству есть что отправить раз в час.
        if minute % 60 == 0:
            assert await sender.send("phone", {}, FAR) is SendResult.sent
        firebase.clock += 60
    # Успехи других устройств отсрочку сломанного не сбрасывают.
    assert len(firebase.times("broken")) < 40


async def test_refusals_of_several_devices_pause_everyone(firebase, sender):
    firebase.broken = {"a", "b", "c", "d"}
    for token in "abcd":
        assert await sender.send(token, {}, FAR) is SendResult.failed
    # После третьего устройства запросов нет.
    assert [token for _, token in firebase.asked] == ["a", "b", "c"]

    # Сбой прошёл: первая же удача снимает отсрочку со всех.
    firebase.broken = set()
    firebase.clock += 60
    for token in "dabc":
        assert await sender.send(token, {}, FAR) is SendResult.sent


async def test_success_between_refusals_means_no_common_failure(firebase, sender):
    firebase.broken = {"a", "b", "c"}
    for token in "abc":
        assert await sender.send(token, {}, FAR) is SendResult.failed
        assert await sender.send("phone", {}, FAR) is SendResult.sent


async def test_simultaneous_refusals_count_as_one(firebase, sender):
    firebase.broken = {str(n) for n in range(10)}
    await asyncio.gather(*(sender.send(token, {}, FAR) for token in firebase.broken))
    assert len(firebase.asked) == 10
    # Пауза — самая короткая.
    firebase.broken = set()
    firebase.clock += 60
    assert await sender.send("0", {}, FAR) is SendResult.sent


@pytest.mark.parametrize("devices", [1, 5])
async def test_pause_leaves_an_attempt_before_the_event(firebase, sender, devices):
    """Сбой длился часы, пауза стала наибольшей. Он кончается сразу после очередной попытки, а
    событие начнётся раньше, чем кончится пауза."""
    tokens = [f"phone{n}" for n in range(devices)]
    firebase.broken = set(tokens)
    while len(firebase.times(tokens[0])) < 9:
        for token in tokens:
            await sender.send(token, {}, FAR)
        firebase.clock += 60
    firebase.broken = set()
    firebase.asked.clear()
    event_at = firebase.clock + 20 * 60
    while firebase.clock < event_at and not firebase.asked:
        await sender.send(tokens[0], {}, int(event_at - firebase.clock))
        firebase.clock += 60
    # Попытка есть и оставляет время до начала, но сразу после отказа её нет.
    assert len(firebase.asked) == 1
    assert 5 * 60 <= event_at - firebase.asked[0][0] <= 15 * 60


async def test_attempts_before_the_event_are_few(firebase, sender):
    firebase.broken = {"a", "b", "c", "d"}
    for token in "abc":
        await sender.send(token, {}, FAR)
    firebase.asked.clear()
    event_at = firebase.clock + 30 * 60
    while firebase.clock < event_at:
        await sender.send("d", {}, int(event_at - firebase.clock))
        firebase.clock += 60
    times = firebase.times("d")
    assert 3 <= len(times) <= 8
    # Последняя попытка — не раньше чем за три минуты до начала.
    assert event_at - times[-1] <= 180
