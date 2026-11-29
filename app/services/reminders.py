"""Напоминания о запланированных событиях.

Раз в минуту сервер ищет пункты расписания, до начала которых осталось не больше
заданного времени, и отправляет напоминание на каждое устройство владельца поездки.
"""

import asyncio
import logging
from datetime import datetime, timedelta

from sqlalchemy import delete, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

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
      -- Грубый отбор по датам: без него каждая проверка считала бы момент начала для всех
      -- пунктов всех поездок, включая давно прошедшие. Запас в сутки покрывает любой пояс.
      AND t.start_date <= :day_to
      AND t.end_date >= :day_from
      AND (t.start_date + i.day_index) BETWEEN :day_from AND :day_to
      AND i.start_time IS NOT NULL
      AND COALESCE(p.name, i.custom_title) IS NOT NULL
      AND {_EVENT_AT} > :now
      AND {_EVENT_AT} <= :horizon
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
    claimed = await session.execute(
        insert(ReminderSent).values(**key).on_conflict_do_nothing().returning(ReminderSent.item_id)
    )
    await session.commit()
    return claimed.first() is not None


async def send_due_reminders(
    session: AsyncSession, sender: PushSender, now: datetime, lead: timedelta
) -> int:
    """Отправляет напоминания о событиях, которые начнутся в ближайшие `lead`.

    Уже начавшиеся события пропускаются: напоминать о них поздно. Возвращает число
    отправленных уведомлений."""
    horizon = now + lead
    params = {
        "now": now,
        "horizon": horizon,
        "day_from": (now - _DAY).date(),
        "day_to": (horizon + _DAY).date(),
    }
    rows = (await session.execute(_DUE_QUERY, params)).mappings().all()

    # Отметка ставится до отправки: так напоминание не уйдёт дважды.
    due = []
    for row in rows:
        key = {"item_id": row["item_id"], "device_id": row["device_id"], "event_at": row["event_at"]}
        if await _claim(session, key):
            due.append((row, key))

    # Отправка идёт одновременно: одно зависшее устройство не задерживает остальные.
    limit = asyncio.Semaphore(SEND_CONCURRENCY)

    async def send(row) -> SendResult:
        async with limit:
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

    results = await asyncio.gather(*(send(row) for row, _ in due))

    sent = 0
    for (row, key), result in zip(due, results, strict=True):
        if result is SendResult.sent:
            sent += 1
        elif result is SendResult.unregistered:
            # На это устройство больше ничего не дойдёт — забываем его.
            await session.execute(delete(Device).where(Device.id == row["device_id"]))
        else:
            # Временный сбой: отметка снимается, при следующей проверке попробуем снова.
            await session.execute(
                delete(ReminderSent).where(
                    ReminderSent.item_id == key["item_id"],
                    ReminderSent.device_id == key["device_id"],
                    ReminderSent.event_at == key["event_at"],
                )
            )
    await session.commit()
    return sent
