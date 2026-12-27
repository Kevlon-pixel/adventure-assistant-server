"""Напоминания о запланированных событиях.

Раз в минуту сервер ищет пункты расписания, до начала которых осталось не больше
заданного времени, и отправляет напоминание на каждое устройство владельца поездки.
"""

import asyncio
import logging
from datetime import datetime, timedelta

from sqlalchemy import delete, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.types import MAX_REMINDER_LEAD_MIN
from app.models.device import Device, ReminderSent
from app.services.push import PushSender, SendResult

log = logging.getLogger("planner.reminders")

# Момент начала пункта: дата поездки плюс номер дня плюс время начала. Время хранится
# без пояса («10:30 по местному»), поэтому в момент времени оно переводится по поясу
# устройства, на которое уйдёт напоминание.
_EVENT_AT = "((t.start_date + i.day_index) + i.start_time) AT TIME ZONE d.timezone"

_DUE_QUERY = text(
    f"""
    SELECT i.id AS item_id, d.id AS device_id, d.token, t.id AS trip_id, t.title AS trip_title,
           COALESCE(p.name, i.custom_title) AS title, i.start_time, {_EVENT_AT} AS event_at
    FROM trip_items i
    JOIN trips t ON t.id = i.trip_id
    JOIN devices d ON d.user_id = t.owner_id
    LEFT JOIN places p ON p.id = i.place_id
    WHERE i.deleted_at IS NULL
      AND t.deleted_at IS NULL
      -- Отметки об отправленном архив не трогает: после возврата поездки они не дадут повтора.
      AND NOT t.archived
      -- Грубый отбор по датам: без него каждая проверка считала бы момент начала для всех
      -- пунктов всех поездок, включая давно прошедшие. Запас в сутки покрывает любой пояс.
      AND t.start_date <= :day_to
      AND t.end_date >= :day_from
      AND (t.start_date + i.day_index) BETWEEN :day_from AND :day_to
      AND i.start_time IS NOT NULL
      AND COALESCE(p.name, i.custom_title) IS NOT NULL
      AND {_EVENT_AT} > :now
      -- Срок у каждого устройства свой; не задан — срок по умолчанию.
      AND {_EVENT_AT} <= :now + COALESCE(d.reminder_lead_min, :lead_min) * interval '1 minute'
      AND NOT EXISTS (
          SELECT 1 FROM reminders_sent r
          WHERE r.item_id = i.id AND r.device_id = d.id AND r.event_at = {_EVENT_AT}
      )
    ORDER BY event_at
    """
)


# Сколько уведомлений отправляется одновременно.
SEND_CONCURRENCY = 10

_DAY = timedelta(days=1)


async def _claim(session: AsyncSession, key: dict) -> bool:
    """Ставит отметку «напоминание отправлено» и сразу фиксирует её. Если серверов
    несколько, напоминание отправит только тот, кто успел поставить отметку первым."""
    try:
        claimed = await session.execute(
            insert(ReminderSent).values(**key).on_conflict_do_nothing().returning(ReminderSent.item_id)
        )
        await session.commit()
    except IntegrityError:
        # Устройство или пункт только что исчезли — напоминать некому или не о чем.
        await session.rollback()
        return False
    return claimed.first() is not None


async def _settle(session: AsyncSession, key: dict, result: SendResult) -> None:
    """Записывает исход отправки. Отметка об отправленном и об отклонённом остаётся."""
    if result is SendResult.unregistered:
        # На это устройство больше ничего не дойдёт — забываем его.
        await session.execute(delete(Device).where(Device.id == key["device_id"]))
    elif result is SendResult.failed:
        # Временный сбой: отметка снимается, при следующей проверке попробуем снова.
        await session.execute(
            delete(ReminderSent).where(
                ReminderSent.item_id == key["item_id"],
                ReminderSent.device_id == key["device_id"],
                ReminderSent.event_at == key["event_at"],
            )
        )
    await session.commit()


async def send_due_reminders(
    session: AsyncSession, sender: PushSender, now: datetime, lead: timedelta
) -> int:
    """Отправляет напоминания о событиях, до начала которых осталось не больше срока,
    выбранного на устройстве, а если он не выбран — не больше `lead`.

    Уже начавшиеся события пропускаются: напоминать о них поздно. Возвращает число
    отправленных уведомлений.

    При остановке процесса начатые отправки доводятся до конца, остальные напоминания
    остаются без отметки: их отправит следующий запуск."""
    params = {
        "now": now,
        "lead_min": int(lead.total_seconds() // 60),
        "day_from": (now - _DAY).date(),
        # Грубый отбор по датам рассчитан на самый большой срок, какой можно выбрать.
        "day_to": (now + timedelta(minutes=MAX_REMINDER_LEAD_MIN) + _DAY).date(),
    }
    rows = (await session.execute(_DUE_QUERY, params)).mappings().all()

    # Отправка идёт одновременно: одно зависшее устройство не задерживает остальные.
    limit = asyncio.Semaphore(SEND_CONCURRENCY)
    # А сессия базы одна на всех, и пользоваться ею можно только по очереди.
    database = asyncio.Lock()
    stopping = False

    async def send(row) -> SendResult:
        try:
            return await sender.send(
                row["token"],
                {
                    "type": "item_reminder",
                    "item_id": str(row["item_id"]),
                    "trip_id": str(row["trip_id"]),
                    "title": row["title"],
                    "body": f"Начало в {row['start_time']:%H:%M} · {row['trip_title']}",
                },
                ttl_s=int((row["event_at"] - now).total_seconds()),
            )
        except Exception:
            # Сбой одной отправки не должен срывать остальные.
            log.exception("reminder send failed")
            return SendResult.failed

    async def deliver(row) -> bool:
        key = {"item_id": row["item_id"], "device_id": row["device_id"], "event_at": row["event_at"]}
        async with limit:
            # Отметка ставится до отправки, чтобы напоминание не ушло дважды, но вплотную к ней:
            # если процесс пропадёт, без напоминания останутся только начатые отправки.
            async with database:
                if stopping or not await _claim(session, key):
                    return False
            result = await send(row)
            async with database:
                await _settle(session, key, result)
            return result is SendResult.sent

    work = asyncio.gather(*(deliver(row) for row in rows), return_exceptions=True)
    try:
        outcomes = await asyncio.shield(work)
    except asyncio.CancelledError:
        stopping = True
        await work
        raise
    for outcome in outcomes:
        if isinstance(outcome, BaseException):
            raise outcome
    return sum(outcomes)
