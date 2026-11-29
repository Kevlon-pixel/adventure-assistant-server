import uuid

from fastapi import APIRouter, HTTPException, status
from sqlalchemy import func, select

from app.api.deps import CurrentUser, SessionDep
from app.models.catalog import Place
from app.models.trip import Trip, TripItem, TripNote
from app.schemas.catalog import PlaceOut
from app.schemas.trip import (
    SyncRequest,
    SyncResponse,
    TripData,
    TripDetail,
    TripItemData,
    TripNoteData,
    TripSummary,
)
from app.services.sync import run_sync

router = APIRouter(tags=["trips"])


@router.post("/sync", response_model=SyncResponse)
async def sync(body: SyncRequest, user: CurrentUser, session: SessionDep) -> SyncResponse:
    """Единственная точка записи поездок: приложение редактирует локальную копию
    и обменивается изменениями с сервером одним запросом."""
    return await run_sync(session, user, body)


@router.get("/trips", response_model=list[TripSummary])
async def list_trips(user: CurrentUser, session: SessionDep) -> list[TripSummary]:
    items_count = (
        select(func.count())
        .select_from(TripItem)
        .where(TripItem.trip_id == Trip.id, TripItem.deleted_at.is_(None))
        .correlate(Trip)
        .scalar_subquery()
    )
    rows = await session.execute(
        select(Trip, items_count)
        .where(Trip.owner_id == user.id, Trip.deleted_at.is_(None))
        .order_by(Trip.start_date.desc(), Trip.id)
    )
    return [
        TripSummary(**TripData.model_validate(trip).model_dump(), items_count=count)
        for trip, count in rows.all()
    ]


@router.get("/trips/{trip_id}", response_model=TripDetail)
async def get_trip(trip_id: uuid.UUID, user: CurrentUser, session: SessionDep) -> TripDetail:
    trip = await session.get(Trip, trip_id)
    # Чужая поездка неотличима от несуществующей.
    if trip is None or trip.owner_id != user.id or trip.deleted_at is not None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Trip not found")
    items = list(
        await session.scalars(
            select(TripItem)
            .where(TripItem.trip_id == trip_id, TripItem.deleted_at.is_(None))
            .order_by(TripItem.day_index, TripItem.position)
        )
    )
    notes = list(
        await session.scalars(
            select(TripNote)
            .where(TripNote.trip_id == trip_id, TripNote.deleted_at.is_(None))
            .order_by(TripNote.created_at)
        )
    )
    place_ids = {i.place_id for i in items if i.place_id is not None}
    places = list(await session.scalars(select(Place).where(Place.id.in_(place_ids)))) if place_ids else []
    return TripDetail(
        trip=TripData.model_validate(trip),
        items=[TripItemData.model_validate(i) for i in items],
        notes=[TripNoteData.model_validate(n) for n in notes],
        places=[PlaceOut.from_model(p) for p in places],
    )
