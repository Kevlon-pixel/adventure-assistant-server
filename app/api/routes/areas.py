import uuid

from fastapi import APIRouter, Query, Request, Response, status

from app.api.deps import OptionalUser, SessionDep, client_address
from app.core.config import get_settings
from app.core.types import AreaStatus
from app.schemas.area import AreaOut, AreaRequest, HotelPage
from app.schemas.trip import Text
from app.services import areas

router = APIRouter(prefix="/areas", tags=["areas"])


@router.post("", response_model=AreaOut, responses={status.HTTP_202_ACCEPTED: {"model": AreaOut}})
async def request_area(
    body: AreaRequest, request: Request, response: Response, user: OptionalUser, session: SessionDep
) -> AreaOut:
    """Места и отели города: 200 — уже загружены, 202 — поставлены в очередь или загружаются.
    Повторный запрос безопасен, а после неудачи начинает новую попытку."""
    settings = get_settings()
    if user is None:
        client, limit = f"ip:{client_address(request)}", settings.area_guest_limit_per_hour
    else:
        client, limit = f"user:{user.id}", settings.area_user_limit_per_hour
    area = await areas.request_area(session, body, client, limit)
    if area.status is not AreaStatus.ready:
        response.status_code = status.HTTP_202_ACCEPTED
    return area


@router.get("/{area_id}", response_model=AreaOut)
async def get_area(area_id: uuid.UUID, session: SessionDep) -> AreaOut:
    return await areas.get_area(session, area_id)


@router.get("/{area_id}/hotels", response_model=HotelPage)
async def list_hotels(
    area_id: uuid.UUID,
    session: SessionDep,
    q: Text | None = Query(default=None, max_length=200, description="Поиск по названию"),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0, le=2**31 - 1),
) -> HotelPage:
    """Отели области по алфавиту. Пока область не загружена, список пуст."""
    return await areas.list_hotels(session, area_id, q, limit, offset)
