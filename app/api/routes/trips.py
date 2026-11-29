from fastapi import APIRouter

from app.api.deps import CurrentUser, SessionDep
from app.schemas.trip import SyncRequest, SyncResponse
from app.services.sync import run_sync

router = APIRouter(tags=["trips"])


@router.post("/sync", response_model=SyncResponse)
async def sync(body: SyncRequest, user: CurrentUser, session: SessionDep) -> SyncResponse:
    """Единственная точка чтения и записи поездок: приложение редактирует локальную копию
    и обменивается изменениями с сервером одним запросом."""
    return await run_sync(session, user, body)
