import uuid

from fastapi import APIRouter, HTTPException, UploadFile, status
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse
from pydantic import BaseModel

from app.api.deps import CurrentUser, OptionalUser, SessionDep, invalid_token
from app.core.config import get_settings
from app.services.storage import (
    ImageTooLargeError,
    InvalidImageError,
    is_catalog_image,
    media_file,
    save_image,
)

router = APIRouter(prefix="/uploads", tags=["uploads"])
# Изображения отдаются по тому же адресу, что записан в заметках и местах: /media/...
media_router = APIRouter(tags=["uploads"])

# Файл по этому адресу не меняется никогда — устройство может хранить его сколько угодно.
MEDIA_CACHE = "private, max-age=31536000, immutable"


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
    except ImageTooLargeError as exc:
        raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, str(exc)) from None
    except InvalidImageError as exc:
        raise HTTPException(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, str(exc)) from None
    return UploadOut(url=url)


@media_router.get("/{owner_id}/{filename}", response_class=FileResponse)
async def get_media(
    owner_id: uuid.UUID, filename: str, user: OptionalUser, session: SessionDep
) -> FileResponse:
    """Загруженное изображение. Фотографии заметок личные: ссылку, попавшую наружу, без
    токена открыть нельзя. Без входа отдаются только фотографии мест каталога — он открыт всем."""
    path = media_file(owner_id, filename)
    if path is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Image not found")
    url = f"{get_settings().media_url_prefix}/{owner_id}/{filename}"
    if user is None and not await is_catalog_image(session, url):
        raise invalid_token()
    return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": MEDIA_CACHE})
