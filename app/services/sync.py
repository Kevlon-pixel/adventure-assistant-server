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
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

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
    for name, value in data.items():
        setattr(row, name, value)


@dataclass
class _Intake:
    """Что накопилось за приём правок одного запроса."""

    now: datetime
    rejected: list[SyncRejection] = field(default_factory=list)
    # Строки, где серверная версия новее присланной: их нужно вернуть независимо от курсора.
    stale: dict[str, set[uuid.UUID]] = field(
        default_factory=lambda: {"trip": set(), "item": set(), "note": set()}
    )

    def reject(self, entity: str, row_id: uuid.UUID, reason: str) -> None:
        self.rejected.append(SyncRejection(entity=entity, id=row_id, reason=reason))

    def data(self, incoming: TripData | TripItemData | TripNoteData) -> dict:
        """Поля присланной строки с временем правки, приведённым к допустимому."""
        data = incoming.model_dump(exclude={"id"})
        data["updated_at"] = _clamp(incoming.updated_at, self.now)
        return data


async def _by_id(session: AsyncSession, model: type, ids: list[uuid.UUID]) -> dict[uuid.UUID, Any]:
    if not ids:
        return {}
    return {row.id: row for row in await session.scalars(select(model).where(model.id.in_(ids)))}


async def _accept_trips(session: AsyncSession, user: User, incoming: list[TripData], intake: _Intake) -> None:
    existing = await _by_id(session, Trip, [t.id for t in incoming])
    for trip in incoming:
        data = intake.data(trip)
        row = existing.get(trip.id)
        if row is None:
            session.add(Trip(id=trip.id, owner_id=user.id, **data))
        elif row.owner_id != user.id:
            intake.reject("trip", trip.id, "forbidden")
        elif data["updated_at"] > row.updated_at:
            _apply(row, data)
        else:
            intake.stale["trip"].add(trip.id)
    await session.flush()


async def _accept_items(
    session: AsyncSession,
    incoming: list[TripItemData],
    existing: dict[uuid.UUID, TripItem],
    owned_trip_ids: set[uuid.UUID],
    intake: _Intake,
) -> None:
    place_ids = {i.place_id for i in incoming if i.place_id is not None}
    known_place_ids = (
        set(await session.scalars(select(Place.id).where(Place.id.in_(place_ids)))) if place_ids else set()
    )
    for item in incoming:
        row = existing.get(item.id)
        if item.trip_id not in owned_trip_ids or (row is not None and row.trip_id not in owned_trip_ids):
            intake.reject("item", item.id, "forbidden")
            continue
        data = intake.data(item)
        if data["place_id"] is not None and data["place_id"] not in known_place_ids:
            # Место могли удалить из каталога, пока устройство было офлайн.
            # Удаление такого пункта всё равно принимается, остальное — нет.
            if data["deleted_at"] is None:
                intake.reject("item", item.id, "place_not_found")
                continue
            data["place_id"] = None
        if row is None:
            session.add(TripItem(id=item.id, **data))
        elif data["updated_at"] > row.updated_at:
            _apply(row, data)
        else:
            intake.stale["item"].add(item.id)
    await session.flush()


async def _accept_notes(
    session: AsyncSession,
    incoming: list[TripNoteData],
    existing: dict[uuid.UUID, TripNote],
    owned_trip_ids: set[uuid.UUID],
    intake: _Intake,
) -> None:
    item_ids = {n.item_id for n in incoming if n.item_id is not None}
    # Пункт, к которому привязана заметка, должен существовать в той же поездке.
    item_trip: dict[uuid.UUID, uuid.UUID] = {}
    if item_ids:
        result = await session.execute(select(TripItem.id, TripItem.trip_id).where(TripItem.id.in_(item_ids)))
        item_trip = {item_id: trip_id for item_id, trip_id in result.all()}
    for note in incoming:
        row = existing.get(note.id)
        if note.trip_id not in owned_trip_ids or (row is not None and row.trip_id not in owned_trip_ids):
            intake.reject("note", note.id, "forbidden")
            continue
        data = intake.data(note)
        if data["item_id"] is not None and item_trip.get(data["item_id"]) != note.trip_id:
            intake.reject("note", note.id, "item_not_found")
            continue
        if row is None:
            session.add(TripNote(id=note.id, **data))
        elif data["updated_at"] > row.updated_at:
            _apply(row, data)
        else:
            intake.stale["note"].add(note.id)
    await session.flush()


async def _owned_trip_ids(session: AsyncSession, user: User, trip_ids: set[uuid.UUID]) -> set[uuid.UUID]:
    if not trip_ids:
        return set()
    return set(await session.scalars(select(Trip.id).where(Trip.owner_id == user.id, Trip.id.in_(trip_ids))))


async def _changes_since(
    session: AsyncSession, user: User, cursor: int, stale: dict[str, set[uuid.UUID]]
) -> tuple[list[Trip], list[TripItem], list[TripNote]]:
    """Строки пользователя, изменённые после курсора, плюс те, чью правку сервер не принял."""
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
    if cursor == 0:
        # Первая синхронизация: новому устройству метки удаления не нужны — удалять у него нечего.
        trip_query = trip_query.where(Trip.deleted_at.is_(None))
        item_query = item_query.where(TripItem.deleted_at.is_(None), Trip.deleted_at.is_(None))
        note_query = note_query.where(TripNote.deleted_at.is_(None), Trip.deleted_at.is_(None))

    # populate_existing: строки, изменённые при приёме, уже лежат в сессии со старым server_seq.
    fresh = {"populate_existing": True}
    trips = list(await session.scalars(trip_query.order_by(Trip.server_seq).execution_options(**fresh)))
    items = list(await session.scalars(item_query.order_by(TripItem.server_seq).execution_options(**fresh)))
    notes = list(await session.scalars(note_query.order_by(TripNote.server_seq).execution_options(**fresh)))
    return trips, items, notes


async def _max_seq(session: AsyncSession, user: User) -> int:
    """Наибольший номер изменения среди всех строк пользователя."""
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
    return max_seq or 0


async def run_sync(session: AsyncSession, user: User, request: SyncRequest) -> SyncResponse:
    intake = _Intake(now=datetime.now(UTC))

    # Синхронизации одного пользователя выполняются строго по очереди. Без этого транзакция,
    # взявшая меньший номер счётчика, могла бы зафиксироваться позже соседней, и клиент,
    # уже сдвинувший курсор, её изменения никогда бы не получил.
    await session.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(str(user.id), 0))))

    # --- Приём правок: сначала поездки, от них зависят права на пункты и заметки ---
    if request.trips:
        await _accept_trips(session, user, request.trips, intake)

    existing_items = await _by_id(session, TripItem, [i.id for i in request.items])
    existing_notes = await _by_id(session, TripNote, [n.id for n in request.notes])
    # Проверяется и поездка из запроса, и та, которой строка принадлежит на сервере сейчас:
    # нельзя ни создать пункт в чужой поездке, ни перехватить чужой пункт, указав свою.
    owned_trip_ids = await _owned_trip_ids(
        session,
        user,
        {i.trip_id for i in request.items}
        | {n.trip_id for n in request.notes}
        | {i.trip_id for i in existing_items.values()}
        | {n.trip_id for n in existing_notes.values()},
    )
    if request.items:
        await _accept_items(session, request.items, existing_items, owned_trip_ids, intake)
    if request.notes:
        await _accept_notes(session, request.notes, existing_notes, owned_trip_ids, intake)

    # --- Выдача изменений ---
    trips, items, notes = await _changes_since(session, user, request.cursor, intake.stale)
    place_ids = {i.place_id for i in items if i.place_id is not None and i.deleted_at is None}
    places = list(await session.scalars(select(Place).where(Place.id.in_(place_ids)))) if place_ids else []

    response = SyncResponse(
        # Курсор двигается до максимума по всем строкам пользователя, а не только по выданным:
        # иначе отфильтрованные при первой синхронизации метки удаления приходили бы в следующей.
        cursor=max(request.cursor, await _max_seq(session, user)),
        trips=[TripData.model_validate(t) for t in trips],
        items=[TripItemData.model_validate(i) for i in items],
        notes=[TripNoteData.model_validate(n) for n in notes],
        places=[PlaceOut.from_model(p) for p in places],
        rejected=intake.rejected,
    )
    await session.commit()
    return response
