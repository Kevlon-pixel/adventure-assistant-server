from fastapi import APIRouter, HTTPException, UploadFile, status
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel

from app.api.deps import CurrentUser
from app.core.config import get_settings
from app.services.storage import InvalidImageError, save_image

router = APIRouter(prefix="/uploads", tags=["uploads"])


class UploadOut(BaseModel):
    url: str


@router.post("/images", response_model=UploadOut, status_code=status.HTTP_201_CREATED)
async def upload_image(file: UploadFile, user: CurrentUser) -> UploadOut:
    """Загрузка фотографии: для заметок пользователя и для карточек мест каталога."""
    limit = get_settings().max_upload_mb * 1024 * 1024
    # Читается на байт больше лимита: так превышение видно, а лишнее в память не попадает.
    data = await file.read(limit + 1)
    if len(data) > limit:
        raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, "Image is too large")
    try:
        # Декодирование и сжатие нагружают процессор, поэтому вынесены из цикла событий.
        url = await run_in_threadpool(save_image, data, user.id)
    except InvalidImageError as exc:
        raise HTTPException(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, str(exc)) from None
    return UploadOut(url=url)
