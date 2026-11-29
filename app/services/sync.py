"""Синхронизация поездок между устройством и сервером.

Клиент работает офлайн и копит правки локально. За один запрос он отправляет изменённые
строки и получает всё, что поменялось на сервере после его курсора.

Правила:
- конфликт решается по времени правки на устройстве (`updated_at`): побеждает более
  поздняя версия. Проигравшая версия клиента не применяется, а серверная возвращается
  в ответе, чтобы устройство её перезаписало;
- удаление — это правка с `deleted_at`, строка остаётся как метка удаления;
- курсор — значение общего счётчика `sync_seq`, а не время: часы устройств и сервера
  могут расходиться, а счётчик монотонен.
"""

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.catalog import Place
from app.models.trip import Trip, TripItem, TripNote
from app.models.user import User
from app.schemas.catalog import PlaceOut
from app.schemas.trip import (
    SyncRejection,
    SyncRequest,
    SyncResponse,
    TripData,
    TripItemData,
    TripNoteData,
)

# Правка «из будущего» дальше этого допуска считается ошибкой часов устройства
# и приводится к серверному времени — иначе она побеждала бы все последующие.
CLOCK_SKEW_TOLERANCE = timedelta(minutes=5)


def _clamp(ts: datetime, now: datetime) -> datetime:
    return now if ts > now + CLOCK_SKEW_TOLERANCE else ts


def _apply(row: object, data: dict) -> None:
    for field, value in data.items():
        setattr(row, field, value)


async def run_sync(session: AsyncSession, user: User, request: SyncRequest) -> SyncResponse:
    now = datetime.now(UTC)
    rejected: list[SyncRejection] = []
    # Строки, где серверная версия новее присланной: их нужно вернуть независимо от курсора.
    stale: dict[str, set[uuid.UUID]] = {"trip": set(), "item": set(), "note": set()}

    # Синхронизации одного пользователя выполняются строго по очереди. Без этого транзакция,
    # взявшая меньший номер счётчика, могла бы зафиксироваться позже соседней, и клиент,
    # уже сдвинувший курсор, её изменения никогда бы не получил.
    await session.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(str(user.id), 0))))

    # --- Поездки ---
    if request.trips:
        existing_trips = {
            t.id: t
            for t in await session.scalars(select(Trip).where(Trip.id.in_([t.id for t in request.trips])))
        }
        for incoming in request.trips:
            data = incoming.model_dump(exclude={"id"})
            data["updated_at"] = _clamp(incoming.updated_at, now)
            row = existing_trips.get(incoming.id)
            if row is None:
                session.add(Trip(id=incoming.id, owner_id=user.id, **data))
            elif row.owner_id != user.id:
                rejected.append(SyncRejection(entity="trip", id=incoming.id, reason="forbidden"))
            elif data["updated_at"] > row.updated_at:
                _apply(row, data)
            else:
                stale["trip"].add(incoming.id)
        await session.flush()

    existing_items = (
        {
            i.id: i
            for i in await session.scalars(
                select(TripItem).where(TripItem.id.in_([i.id for i in request.items]))
            )
        }
        if request.items
        else {}
    )
    existing_notes = (
        {
            n.id: n
            for n in await session.scalars(
                select(TripNote).where(TripNote.id.in_([n.id for n in request.notes]))
            )
        }
        if request.notes
        else {}
    )

    # Проверяется и поездка из запроса, и та, которой строка принадлежит на сервере сейчас:
    # нельзя ни создать пункт в чужой поездке, ни перехватить чужой пункт, указав свою.
    referenced_trip_ids = (
        {i.trip_id for i in request.items}
        | {n.trip_id for n in request.notes}
        | {i.trip_id for i in existing_items.values()}
        | {n.trip_id for n in existing_notes.values()}
    )
    owned_trip_ids: set[uuid.UUID] = set()
    if referenced_trip_ids:
        owned_trip_ids = set(
            await session.scalars(
                select(Trip.id).where(Trip.owner_id == user.id, Trip.id.in_(referenced_trip_ids))
            )
        )

    # --- Пункты расписания ---
    if request.items:
        place_ids = {i.place_id for i in request.items if i.place_id is not None}
        known_place_ids = (
            set(await session.scalars(select(Place.id).where(Place.id.in_(place_ids))))
            if place_ids
            else set()
        )
        for incoming in request.items:
            row = existing_items.get(incoming.id)
            if incoming.trip_id not in owned_trip_ids or (
                row is not None and row.trip_id not in owned_trip_ids
            ):
                rejected.append(SyncRejection(entity="item", id=incoming.id, reason="forbidden"))
                continue
            data = incoming.model_dump(exclude={"id"})
            data["updated_at"] = _clamp(incoming.updated_at, now)
            if data["place_id"] is not None and data["place_id"] not in known_place_ids:
                # Место могли удалить из каталога, пока устройство было офлайн.
                # Удаление такого пункта всё равно принимается, остальное — нет.
                if data["deleted_at"] is None:
                    rejected.append(SyncRejection(entity="item", id=incoming.id, reason="place_not_found"))
                    continue
                data["place_id"] = None
            if row is None:
                session.add(TripItem(id=incoming.id, **data))
            elif data["updated_at"] > row.updated_at:
                _apply(row, data)
            else:
                stale["item"].add(incoming.id)
        await session.flush()

    # --- Заметки ---
    if request.notes:
        item_ids = {n.item_id for n in request.notes if n.item_id is not None}
        # Пункт, к которому привязана заметка, должен существовать в той же поездке.
        item_trip: dict[uuid.UUID, uuid.UUID] = {}
        if item_ids:
            result = await session.execute(
                select(TripItem.id, TripItem.trip_id).where(TripItem.id.in_(item_ids))
            )
            item_trip = {item_id: trip_id for item_id, trip_id in result.all()}
        for incoming in request.notes:
            row = existing_notes.get(incoming.id)
            if incoming.trip_id not in owned_trip_ids or (
                row is not None and row.trip_id not in owned_trip_ids
            ):
                rejected.append(SyncRejection(entity="note", id=incoming.id, reason="forbidden"))
                continue
            data = incoming.model_dump(exclude={"id"})
            data["updated_at"] = _clamp(incoming.updated_at, now)
            if data["item_id"] is not None and item_trip.get(data["item_id"]) != incoming.trip_id:
                rejected.append(SyncRejection(entity="note", id=incoming.id, reason="item_not_found"))
                continue
            if row is None:
                session.add(TripNote(id=incoming.id, **data))
            elif data["updated_at"] > row.updated_at:
                _apply(row, data)
            else:
                stale["note"].add(incoming.id)
        await session.flush()

    # --- Выдача изменений ---
    cursor = request.cursor
    first_sync = cursor == 0
    # populate_existing: строки, изменённые выше, уже лежат в сессии со старым server_seq.
    fresh = {"populate_existing": True}

    trip_query = select(Trip).where(
        Trip.owner_id == user.id,
        or_(Trip.server_seq > cursor, Trip.id.in_(stale["trip"])),
    )
    item_query = (
        select(TripItem)
        .join(Trip, Trip.id == TripItem.trip_id)
        .where(
            Trip.owner_id == user.id,
            or_(TripItem.server_seq > cursor, TripItem.id.in_(stale["item"])),
        )
    )
    note_query = (
        select(TripNote)
        .join(Trip, Trip.id == TripNote.trip_id)
        .where(
            Trip.owner_id == user.id,
            or_(TripNote.server_seq > cursor, TripNote.id.in_(stale["note"])),
        )
    )
    if first_sync:
        # Новому устройству метки удаления не нужны: удалять у него нечего.
        trip_query = trip_query.where(Trip.deleted_at.is_(None))
        item_query = item_query.where(TripItem.deleted_at.is_(None), Trip.deleted_at.is_(None))
        note_query = note_query.where(TripNote.deleted_at.is_(None), Trip.deleted_at.is_(None))

    trips = list(await session.scalars(trip_query.order_by(Trip.server_seq).execution_options(**fresh)))
    items = list(await session.scalars(item_query.order_by(TripItem.server_seq).execution_options(**fresh)))
    notes = list(await session.scalars(note_query.order_by(TripNote.server_seq).execution_options(**fresh)))

    # Курсор двигается до максимума по всем строкам пользователя, а не только по выданным:
    # иначе отфильтрованные при первой синхронизации метки удаления приходили бы в следующей.
    max_seq = await session.scalar(
        select(
            func.greatest(
                select(func.coalesce(func.max(Trip.server_seq), 0))
                .where(Trip.owner_id == user.id)
                .scalar_subquery(),
                select(func.coalesce(func.max(TripItem.server_seq), 0))
                .join(Trip, Trip.id == TripItem.trip_id)
                .where(Trip.owner_id == user.id)
                .scalar_subquery(),
                select(func.coalesce(func.max(TripNote.server_seq), 0))
                .join(Trip, Trip.id == TripNote.trip_id)
                .where(Trip.owner_id == user.id)
                .scalar_subquery(),
            )
        )
    )

    place_ids = {i.place_id for i in items if i.place_id is not None and i.deleted_at is None}
    places = list(await session.scalars(select(Place).where(Place.id.in_(place_ids)))) if place_ids else []

    response = SyncResponse(
        cursor=max(cursor, max_seq or 0),
        trips=[TripData.model_validate(t) for t in trips],
        items=[TripItemData.model_validate(i) for i in items],
        notes=[TripNoteData.model_validate(n) for n in notes],
        places=[PlaceOut.from_model(p) for p in places],
        rejected=rejected,
    )
    await session.commit()
    return response
