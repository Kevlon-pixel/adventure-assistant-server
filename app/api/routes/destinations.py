from fastapi import APIRouter, Depends, Path, Query

from app.api.deps import SessionDep, limit_guests
from app.schemas.address import AddressOut
from app.schemas.destination import CountryOut, DestinationOut
from app.services import destinations
from app.services.address import find_address

router = APIRouter(prefix="/destinations", tags=["destinations"])

# Больше в целочисленный столбец базы не помещается.
MAX_ID = 2**31 - 1


@router.get("/search", response_model=list[DestinationOut])
async def search_destinations(
    session: SessionDep,
    q: str = Query(min_length=1, max_length=200, description="Начало названия"),
    limit: int = Query(default=10, ge=1, le=20),
    country: str | None = Query(default=None, pattern="^[A-Za-z]{2}$", description="Код страны"),
) -> list[dict]:
    """Населённые пункты по началу русского, основного или латинского названия."""
    return await destinations.search(session, q, limit, country)


@router.get("/countries", response_model=list[CountryOut])
async def list_countries(session: SessionDep) -> list[dict]:
    """Страны справочника по алфавиту."""
    return await destinations.countries(session)


@router.get("/resolve", response_model=DestinationOut)
async def resolve_destination(
    session: SessionDep,
    lat: float = Query(ge=-90, le=90),
    lon: float = Query(ge=-180, le=180),
    name: str | None = Query(default=None, max_length=200, description="Подпись с карты"),
) -> DestinationOut:
    """Населённый пункт для точки, выбранной на карте."""
    return await destinations.resolve(session, lat, lon, name)


@router.get("/address", response_model=AddressOut, dependencies=[Depends(limit_guests)])
async def get_address(
    session: SessionDep,
    lat: float = Query(ge=-90, le=90),
    lon: float = Query(ge=-180, le=180),
) -> AddressOut:
    """Улица и дом для точки, выбранной на карте."""
    # Проверка токена прочитала пользователя и держит соединение с базой, а дальше запрос ждёт
    # Redis и внешний сервер: соединение возвращается в пул сейчас.
    await session.commit()
    return await find_address(lat, lon)


@router.get("/{destination_id}", response_model=DestinationOut)
async def get_destination(session: SessionDep, destination_id: int = Path(ge=1, le=MAX_ID)) -> DestinationOut:
    return await destinations.get(session, destination_id)
