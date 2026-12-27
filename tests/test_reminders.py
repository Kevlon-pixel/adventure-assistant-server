import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from app.core.db import get_sessionmaker
from app.models import Device, ReminderSent
from app.services.push import SendResult
from app.services.reminders import SEND_CONCURRENCY, send_due_reminders

LEAD = timedelta(minutes=30)
# Калининград — UTC+2 круглый год: 10:30 по местному — это 08:30 UTC.
KALININGRAD = "Europe/Kaliningrad"
EVENT_UTC = datetime(2027, 5, 2, 8, 30, tzinfo=UTC)


class FakeSender:
    """Запоминает отправленное и отвечает заданным результатом."""

    def __init__(self, result: SendResult = SendResult.sent) -> None:
        self.result = result
        self.sent: list[tuple[str, dict[str, str], int]] = []

    async def send(self, token: str, data: dict[str, str], ttl_s: int) -> SendResult:
        self.sent.append((token, data, ttl_s))
        return self.result


def now_iso() -> str:
    return datetime.now(UTC).isoformat()


async def register(
    client, account, token: str = "device-token", timezone: str = KALININGRAD, lead_min: int | None = None
) -> None:
    body = {"token": token, "platform": "android", "timezone": timezone}
    if lead_min is not None:
        body["reminder_lead_min"] = lead_min
    response = await client.put("/devices", json=body, headers=account.headers)
    assert response.status_code == 204, response.text


async def plan_item(client, account, *, start_time: str | None = "10:30:00", **item) -> tuple[dict, dict]:
    """Поездка с 1 мая 2027 и один пункт на второй день (2 мая)."""
    trip = {
        "id": str(uuid.uuid4()),
        "title": "Калининград",
        "start_date": "2027-05-01",
        "end_date": "2027-05-03",
        "updated_at": now_iso(),
    }
    entry = {
        "id": str(uuid.uuid4()),
        "trip_id": trip["id"],
        "custom_title": "Музей янтаря",
        "day_index": 1,
        "position": 0,
        "start_time": start_time,
        "updated_at": now_iso(),
        **item,
    }
    response = await client.post("/sync", json={"trips": [trip], "items": [entry]}, headers=account.headers)
    assert response.status_code == 200 and response.json()["rejected"] == [], response.text
    return trip, entry


async def run(sender: FakeSender, now: datetime) -> int:
    async with get_sessionmaker()() as session:
        return await send_due_reminders(session, sender, now, LEAD)


async def test_reminder_is_sent_once_within_lead_window(client, make_account):
    account = await make_account()
    await register(client, account)
    trip, item = await plan_item(client, account)
    sender = FakeSender()

    # За час до начала — рано.
    assert await run(sender, EVENT_UTC - timedelta(minutes=60)) == 0
    # За 25 минут — пора.
    assert await run(sender, EVENT_UTC - timedelta(minutes=25)) == 1
    token, data, ttl_s = sender.sent[0]
    assert token == "device-token"
    assert data == {
        "type": "item_reminder",
        "item_id": item["id"],
        "trip_id": trip["id"],
        "title": "Музей янтаря",
        "body": "Начало в 10:30 · Калининград",
    }
    # Уведомление живёт до начала события и не дольше.
    assert ttl_s == 25 * 60

    # Следующие проверки то же событие не дублируют.
    assert await run(sender, EVENT_UTC - timedelta(minutes=24)) == 0
    assert len(sender.sent) == 1


async def test_each_device_has_its_own_lead_time(client, make_account):
    account = await make_account()
    await register(client, account, token="default-phone")
    await register(client, account, token="early-phone", lead_min=120)
    await register(client, account, token="late-phone", lead_min=10)
    await plan_item(client, account)
    sender = FakeSender()

    # За полтора часа: напоминание получает только устройство, где выбрано «за два часа».
    assert await run(sender, EVENT_UTC - timedelta(minutes=90)) == 1
    # За 25 минут: очередь устройства со сроком по умолчанию.
    assert await run(sender, EVENT_UTC - timedelta(minutes=25)) == 1
    # За 5 минут: и того, где выбрано «за 10 минут».
    assert await run(sender, EVENT_UTC - timedelta(minutes=5)) == 1
    assert [token for token, _, _ in sender.sent] == ["early-phone", "default-phone", "late-phone"]

    # Срок меняется повторной регистрацией; слишком большой и слишком малый отклоняются.
    for bad in (1, 100_000):
        refused = await client.put(
            "/devices",
            json={"token": "t", "platform": "android", "timezone": KALININGRAD, "reminder_lead_min": bad},
            headers=account.headers,
        )
        assert refused.status_code == 422


async def test_event_time_follows_device_timezone(client, make_account):
    account = await make_account()
    # То же «10:30», но телефон в Москве (UTC+3): событие наступает на час раньше по UTC.
    await register(client, account, timezone="Europe/Moscow")
    await plan_item(client, account)
    sender = FakeSender()

    assert await run(sender, datetime(2027, 5, 2, 6, 50, tzinfo=UTC)) == 0
    assert await run(sender, datetime(2027, 5, 2, 7, 10, tzinfo=UTC)) == 1
    # По калининградскому счёту в этот момент до события оставалось бы больше часа.


async def test_started_untimed_and_deleted_items_are_skipped(client, make_account):
    account = await make_account()
    await register(client, account)
    sender = FakeSender()

    await plan_item(client, account, start_time=None)
    _, deleted = await plan_item(client, account)
    await client.post(
        "/sync",
        json={"items": [{**deleted, "deleted_at": now_iso(), "updated_at": now_iso()}]},
        headers=account.headers,
    )
    assert await run(sender, EVENT_UTC - timedelta(minutes=10)) == 0

    # Событие уже началось — напоминать поздно.
    await plan_item(client, account)
    assert await run(sender, EVENT_UTC + timedelta(minutes=1)) == 0
    assert sender.sent == []


async def test_archived_trip_is_silent_until_returned(client, make_account):
    account = await make_account()
    await register(client, account)
    trip, first = await plan_item(client, account)
    sender = FakeSender()

    async def archive(value: bool, **extra) -> None:
        body = {"trips": [{**trip, "archived": value, "updated_at": now_iso()}], **extra}
        response = await client.post("/sync", json=body, headers=account.headers)
        assert response.status_code == 200 and response.json()["rejected"] == [], response.text

    assert await run(sender, EVENT_UTC - timedelta(minutes=25)) == 1

    # Второй пункт появляется вместе с уходом поездки в архив: напоминания о нём нет.
    second = {**first, "id": str(uuid.uuid4()), "custom_title": "Кафедральный собор", "updated_at": now_iso()}
    await archive(True, items=[second])
    assert await run(sender, EVENT_UTC - timedelta(minutes=20)) == 0

    # После возврата приходит только неотправленное: первое напоминание не повторяется.
    await archive(False)
    assert await run(sender, EVENT_UTC - timedelta(minutes=15)) == 1
    assert [data["item_id"] for _, data, _ in sender.sent] == [first["id"], second["id"]]


async def test_rescheduled_item_gets_new_reminder(client, make_account):
    account = await make_account()
    await register(client, account)
    _, item = await plan_item(client, account)
    sender = FakeSender()
    assert await run(sender, EVENT_UTC - timedelta(minutes=20)) == 1

    # Пункт перенесли на 11:00 — это новое событие.
    moved = {**item, "start_time": "11:00:00", "updated_at": now_iso()}
    await client.post("/sync", json={"items": [moved]}, headers=account.headers)
    assert await run(sender, EVENT_UTC - timedelta(minutes=10)) == 0
    assert await run(sender, EVENT_UTC + timedelta(minutes=5)) == 1
    assert sender.sent[-1][1]["body"] == "Начало в 11:00 · Калининград"


async def test_every_device_of_owner_is_notified_and_only_owner(client, make_account):
    owner = await make_account()
    stranger = await make_account()
    await register(client, owner, token="phone")
    await register(client, owner, token="tablet")
    await register(client, stranger, token="other")
    await plan_item(client, owner)
    sender = FakeSender()

    assert await run(sender, EVENT_UTC - timedelta(minutes=5)) == 2
    assert {token for token, _, _ in sender.sent} == {"phone", "tablet"}


async def test_dead_token_is_forgotten(client, make_account):
    account = await make_account()
    await register(client, account)
    await plan_item(client, account)

    assert await run(FakeSender(SendResult.unregistered), EVENT_UTC - timedelta(minutes=5)) == 0
    async with get_sessionmaker()() as session:
        assert (await session.scalars(select(Device))).all() == []


async def test_failed_send_is_retried(client, make_account):
    account = await make_account()
    await register(client, account)
    await plan_item(client, account)

    assert await run(FakeSender(SendResult.failed), EVENT_UTC - timedelta(minutes=20)) == 0
    async with get_sessionmaker()() as session:
        assert (await session.scalars(select(ReminderSent))).all() == []
    # Сбой был временным: следующая проверка отправляет напоминание.
    assert await run(FakeSender(), EVENT_UTC - timedelta(minutes=19)) == 1


async def test_device_registration(client, make_account):
    first = await make_account()
    second = await make_account()
    body = {"token": "shared-phone", "platform": "android", "timezone": KALININGRAD}

    assert (await client.put("/devices", json=body)).status_code == 401
    assert (
        await client.put("/devices", json={**body, "timezone": "Mars/Olympus"}, headers=first.headers)
    ).status_code == 422
    assert (
        await client.put("/devices", json={**body, "platform": "windows"}, headers=first.headers)
    ).status_code == 422

    await register(client, first, token="shared-phone")
    # На том же телефоне вошёл другой человек: устройство переходит к нему.
    await register(client, second, token="shared-phone", timezone="Europe/Moscow")
    async with get_sessionmaker()() as session:
        device = (await session.scalars(select(Device))).one()
        assert str(device.user_id) == second.id and device.timezone == "Europe/Moscow"

    # Прежний владелец отключить чужое устройство не может, нынешний — может.
    await client.delete("/devices", params={"token": "shared-phone"}, headers=first.headers)
    async with get_sessionmaker()() as session:
        assert len((await session.scalars(select(Device))).all()) == 1
    assert (
        await client.delete("/devices", params={"token": "shared-phone"}, headers=second.headers)
    ).status_code == 204
    async with get_sessionmaker()() as session:
        assert (await session.scalars(select(Device))).all() == []


async def marks() -> int:
    async with get_sessionmaker()() as session:
        return len((await session.scalars(select(ReminderSent))).all())


async def test_rejected_message_keeps_the_device_and_is_not_repeated(client, make_account):
    account = await make_account()
    await register(client, account)
    await plan_item(client, account)

    assert await run(FakeSender(SendResult.rejected), EVENT_UTC - timedelta(minutes=20)) == 0
    async with get_sessionmaker()() as session:
        assert len((await session.scalars(select(Device))).all()) == 1
    # То же сообщение отклонят и в следующий раз.
    sender = FakeSender()
    assert await run(sender, EVENT_UTC - timedelta(minutes=19)) == 0
    assert sender.sent == []


async def test_dead_device_with_several_reminders(client, make_account):
    account = await make_account()
    await register(client, account)
    for _ in range(SEND_CONCURRENCY + 2):
        await plan_item(client, account)

    assert await run(FakeSender(SendResult.unregistered), EVENT_UTC - timedelta(minutes=5)) == 0
    async with get_sessionmaker()() as session:
        assert (await session.scalars(select(Device))).all() == []


class SlowSender(FakeSender):
    """Держит отправку, пока её не отпустят."""

    def __init__(self) -> None:
        super().__init__()
        self.busy = asyncio.Event()
        self.go = asyncio.Event()

    async def send(self, token: str, data: dict[str, str], ttl_s: int) -> SendResult:
        if len(self.sent) + 1 >= SEND_CONCURRENCY:
            self.busy.set()
        self.sent.append((token, data, ttl_s))
        await self.go.wait()
        return self.result


async def stopped(sender: SlowSender, now: datetime) -> None:
    """Останавливает рассылку на середине, как это делает worker."""
    task = asyncio.create_task(run(sender, now))
    await asyncio.wait_for(sender.busy.wait(), 10)
    task.cancel()
    await asyncio.sleep(0.05)
    assert not task.done()
    sender.go.set()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_stopped_worker_neither_loses_nor_repeats_reminders(client, make_account):
    account = await make_account()
    await register(client, account)
    planned = {(await plan_item(client, account))[1]["id"] for _ in range(SEND_CONCURRENCY + 3)}

    first = SlowSender()
    await stopped(first, EVENT_UTC - timedelta(minutes=20))
    # Начатое доведено до конца, остальное не помечено.
    assert len(first.sent) == await marks() == SEND_CONCURRENCY

    second = FakeSender()
    assert await run(second, EVENT_UTC - timedelta(minutes=19)) == 3
    sent = [data["item_id"] for _, data, _ in first.sent + second.sent]
    assert len(sent) == len(planned) and set(sent) == planned


async def test_failure_during_stop_is_retried_later(client, make_account):
    account = await make_account()
    await register(client, account)
    for _ in range(SEND_CONCURRENCY):
        await plan_item(client, account)

    sender = SlowSender()
    sender.result = SendResult.failed
    await stopped(sender, EVENT_UTC - timedelta(minutes=20))
    assert await marks() == 0


async def test_only_started_sends_are_marked(client, make_account):
    """Процесс, убитый посреди рассылки, теряет не всю очередь, а только начатые отправки."""
    account = await make_account()
    await register(client, account)
    for _ in range(SEND_CONCURRENCY + 3):
        await plan_item(client, account)

    sender = SlowSender()
    task = asyncio.create_task(run(sender, EVENT_UTC - timedelta(minutes=20)))
    await asyncio.wait_for(sender.busy.wait(), 10)
    assert await marks() == SEND_CONCURRENCY
    sender.go.set()
    assert await task == SEND_CONCURRENCY + 3
