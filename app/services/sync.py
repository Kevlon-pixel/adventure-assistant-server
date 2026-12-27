"""Синхронизация поездок между устройством и сервером.

Клиент работает офлайн и копит правки локально. За один запрос он отправляет изменённые
строки и получает всё, что поменялось на сервере после его курсора.

Правила:
- конфликт решается по времени правки на устройстве (`updated_at`): побеждает более
  поздняя версия. Проигравшая версия клиента не применяется, а серверная возвращается
  в ответе, чтобы устройство её перезаписало;
- удаление — это правка с `deleted_at`, строка остаётся как метка удаления;
- курсор — значение общего счётчика `sync_seq`, а не время: часы устройств и сервера
  могут расходиться, а счётчик монотонен;
- недопустимая строка отклоняется одна (`invalid`), остальные принимаются. Строки новой
  поездки или пункта, отклонённых в этом же запросе, ждут исправления (`parent_rejected`);
- удаление принимается и с недопустимым содержимым: содержимое на сервере не меняется;
- поездка без поля `destinations`, `travel_profile` или `archived` пришла от приложения,
  которое о нём не знает: сохранённое значение не меняется;
- правка, вернувшая удалённую поездку, возвращает на все устройства и её пункты и заметки.
"""

import asyncio
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.base import sync_seq
from app.models.catalog import Place
from app.models.trip import Trip, TripItem, TripNote
from app.models.user import User
from app.schemas.catalog import PlaceOut
from app.schemas.trip import (
    InvalidRow,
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

# Поля поездки, о которых прежние приложения не знают и потому не присылают.
_OPTIONAL_TRIP_FIELDS = {"destinations", "travel_profile", "archived"}

# Код ошибки PostgreSQL: строка занята другой транзакцией.
_LOCK_NOT_AVAILABLE = "55P03"
_LOCK_RETRY_S = 0.05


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
    # Отклонённые строки, которых нет на сервере: их дочерним строкам не к чему привязаться.
    missing: dict[str, set[uuid.UUID]] = field(default_factory=lambda: {"trip": set(), "item": set()})

    def reject(self, entity: str, row_id: uuid.UUID, reason: str) -> None:
        self.rejected.append(SyncRejection(entity=entity, id=row_id, reason=reason))

    def data(self, incoming: TripData | TripItemData | TripNoteData) -> dict:
        """Поля присланной строки с временем правки, приведённым к допустимому."""
        data = incoming.model_dump(exclude={"id"})
        data["updated_at"] = _clamp(incoming.updated_at, self.now)
        return data


def _latest(rows: list) -> dict[uuid.UUID, Any]:
    """Самая поздняя версия каждой строки: один id может прийти в пачке несколько раз."""
    latest: dict[uuid.UUID, Any] = {}
    for row in rows:
        known = latest.get(row.id)
        if known is None or (
            row.updated_at is not None and (known.updated_at is None or row.updated_at > known.updated_at)
        ):
            latest[row.id] = row
    return latest


def _valid(rows: list) -> list:
    return [row for row in rows if not isinstance(row, InvalidRow)]


def _accept_invalid(entity: str, incoming: InvalidRow, row: Any | None, intake: _Intake) -> None:
    """Из строки с недопустимым содержимым можно принять только удаление. Права на `row`
    проверяет вызывающий."""
    if row is None or incoming.deleted_at is None or incoming.updated_at is None:
        intake.reject(entity, incoming.id, "invalid")
        if row is None and entity in intake.missing:
            intake.missing[entity].add(incoming.id)
        return
    updated_at = _clamp(incoming.updated_at, intake.now)
    if updated_at > row.updated_at:
        _apply(row, {"deleted_at": incoming.deleted_at, "updated_at": updated_at})
    else:
        intake.stale[entity].add(incoming.id)


async def _by_id(session: AsyncSession, model: type, ids: list[uuid.UUID]) -> dict[uuid.UUID, Any]:
    if not ids:
        return {}
    return {row.id: row for row in await session.scalars(select(model).where(model.id.in_(ids)))}


async def _resend_content(session: AsyncSession, trip_ids: set[uuid.UUID]) -> None:
    """Выдаёт содержимому возвращённых поездок новые номера изменений: устройства, успевшие
    применить удаление, стёрли его у себя, а курсор их уже дальше прежних номеров.

    Время правки не меняется: сами строки никто не редактировал. Удалённым по отдельности новый
    номер не нужен — метку удаления устройства получают и по прежнему."""
    for model in (TripItem, TripNote):
        await session.execute(
            update(model)
            .where(model.trip_id.in_(trip_ids), model.deleted_at.is_(None))
            .values(server_seq=sync_seq.next_value())
            .execution_options(synchronize_session=False)
        )


async def _accept_trips(
    session: AsyncSession, user: User, incoming: list[TripData | InvalidRow], intake: _Intake
) -> None:
    existing = await _by_id(session, Trip, [t.id for t in incoming])
    latest = _latest(incoming)
    restored: set[uuid.UUID] = set()
    for trip in incoming:
        row = existing.get(trip.id)
        if row is not None and row.owner_id != user.id:
            intake.reject("trip", trip.id, "forbidden")
            continue
        if latest[trip.id] is not trip:
            continue
        if isinstance(trip, InvalidRow):
            _accept_invalid("trip", trip, row, intake)
            continue
        data = intake.data(trip)
        for name in _OPTIONAL_TRIP_FIELDS - trip.model_fields_set:
            del data[name]
        if row is None:
            session.add(Trip(id=trip.id, owner_id=user.id, **data))
        elif data["updated_at"] > row.updated_at:
            if row.deleted_at is not None and trip.deleted_at is None:
                restored.add(trip.id)
            _apply(row, data)
        else:
            intake.stale["trip"].add(trip.id)
    await session.flush()
    if restored:
        await _resend_content(session, restored)


def _is_forbidden(
    incoming: TripItemData | TripNoteData | InvalidRow,
    row: TripItem | TripNote | None,
    owned_trip_ids: set[uuid.UUID],
    intake: _Intake,
) -> bool:
    """Проверяется и поездка из запроса, и та, которой строка принадлежит на сервере сейчас:
    нельзя ни создать пункт в чужой поездке, ни перехватить чужой пункт, указав свою."""
    if row is not None and row.trip_id not in owned_trip_ids:
        return True
    # Поездка недопустимой строки неизвестна, но и записана не будет. А отклонённая в этом
    # запросе новая поездка не чужая: её просто ещё нет.
    return (
        not isinstance(incoming, InvalidRow)
        and incoming.trip_id not in owned_trip_ids
        and incoming.trip_id not in intake.missing["trip"]
    )


async def _hold_places(session: AsyncSession, place_ids: set[uuid.UUID]) -> set[uuid.UUID]:
    """Существующие из мест. До конца транзакции их не удалят: иначе пункт сослался бы на место,
    которого уже нет.

    Удаление места и импорт каталога занимают места, а потом пункты, причём импорт — много мест в
    своём порядке. Чтобы не ждать друг друга по кругу, места занимаются раньше любых других строк
    и все сразу: пока хоть одно занято, остальные отпускаются."""
    if not place_ids:
        return set()
    query = select(Place.id).where(Place.id.in_(place_ids))
    query = query.with_for_update(read=True, key_share=True, nowait=True)
    while True:
        try:
            async with session.begin_nested():
                return set(await session.scalars(query))
        except DBAPIError as error:
            if getattr(error.orig, "sqlstate", None) != _LOCK_NOT_AVAILABLE:
                raise
        await asyncio.sleep(_LOCK_RETRY_S)


async def _accept_items(
    session: AsyncSession,
    incoming: list[TripItemData | InvalidRow],
    existing: dict[uuid.UUID, TripItem],
    owned_trip_ids: set[uuid.UUID],
    known_place_ids: set[uuid.UUID],
    intake: _Intake,
) -> None:
    latest = _latest(incoming)
    for item in incoming:
        row = existing.get(item.id)
        if _is_forbidden(item, row, owned_trip_ids, intake):
            intake.reject("item", item.id, "forbidden")
            continue
        if latest[item.id] is not item:
            continue
        if isinstance(item, InvalidRow):
            _accept_invalid("item", item, row, intake)
            continue
        if item.trip_id in intake.missing["trip"]:
            intake.reject("item", item.id, "parent_rejected")
            if row is None:
                intake.missing["item"].add(item.id)
            continue
        data = intake.data(item)
        if data["place_id"] is not None and data["place_id"] not in known_place_ids:
            # Место могли удалить из каталога, пока устройство было офлайн.
            # Удаление такого пункта всё равно принимается, остальное — нет.
            if data["deleted_at"] is None:
                intake.reject("item", item.id, "place_not_found")
                if row is None:
                    intake.missing["item"].add(item.id)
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
    incoming: list[TripNoteData | InvalidRow],
    existing: dict[uuid.UUID, TripNote],
    owned_trip_ids: set[uuid.UUID],
    intake: _Intake,
) -> None:
    item_ids = {n.item_id for n in _valid(incoming) if n.item_id is not None}
    # Пункт, к которому привязана заметка, должен существовать в той же поездке.
    item_trip: dict[uuid.UUID, uuid.UUID] = {}
    if item_ids:
        result = await session.execute(select(TripItem.id, TripItem.trip_id).where(TripItem.id.in_(item_ids)))
        item_trip = {item_id: trip_id for item_id, trip_id in result.all()}
    latest = _latest(incoming)
    for note in incoming:
        row = existing.get(note.id)
        if _is_forbidden(note, row, owned_trip_ids, intake):
            intake.reject("note", note.id, "forbidden")
            continue
        if latest[note.id] is not note:
            continue
        if isinstance(note, InvalidRow):
            _accept_invalid("note", note, row, intake)
            continue
        if note.trip_id in intake.missing["trip"] or note.item_id in intake.missing["item"]:
            intake.reject("note", note.id, "parent_rejected")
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
    known_place_ids = await _hold_places(
        session, {i.place_id for i in _valid(request.items) if i.place_id is not None}
    )

    # --- Приём правок: сначала поездки, от них зависят права на пункты и заметки ---
    if request.trips:
        await _accept_trips(session, user, request.trips, intake)

    existing_items = await _by_id(session, TripItem, [i.id for i in request.items])
    existing_notes = await _by_id(session, TripNote, [n.id for n in request.notes])
    owned_trip_ids = await _owned_trip_ids(
        session,
        user,
        {i.trip_id for i in _valid(request.items)}
        | {n.trip_id for n in _valid(request.notes)}
        | {i.trip_id for i in existing_items.values()}
        | {n.trip_id for n in existing_notes.values()},
    )
    if request.items:
        await _accept_items(session, request.items, existing_items, owned_trip_ids, known_place_ids, intake)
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
