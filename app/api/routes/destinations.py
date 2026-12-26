from fastapi import APIRouter, Path, Query

from app.api.deps import SessionDep
from app.schemas.destination import DestinationOut
from app.services import destinations

router = APIRouter(prefix="/destinations", tags=["destinations"])

# Больше в целочисленный столбец базы не помещается.
MAX_ID = 2**31 - 1


@router.get("/search", response_model=list[DestinationOut])
async def search_destinations(
    session: SessionDep,
    q: str = Query(min_length=1, max_length=200, description="Начало названия"),
    limit: int = Query(default=10, ge=1, le=20),
) -> list[dict]:
    """Населённые пункты по началу русского, основного или латинского названия."""
    return await destinations.search(session, q, limit)


@router.get("/resolve", response_model=DestinationOut)
async def resolve_destination(
    session: SessionDep,
    lat: float = Query(ge=-90, le=90),
    lon: float = Query(ge=-180, le=180),
    name: str | None = Query(default=None, max_length=200, description="Подпись с карты"),
) -> DestinationOut:
    """Населённый пункт для точки, выбранной на карте."""
    return await destinations.resolve(session, lat, lon, name)


@router.get("/{destination_id}", response_model=DestinationOut)
async def get_destination(session: SessionDep, destination_id: int = Path(ge=1, le=MAX_ID)) -> DestinationOut:
    return await destinations.get(session, destination_id)
