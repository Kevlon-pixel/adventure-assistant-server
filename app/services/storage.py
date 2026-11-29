import io
import logging
import re
import uuid
from datetime import datetime, timedelta
from pathlib import Path

from PIL import Image, ImageOps, UnidentifiedImageError
from sqlalchemy import exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models.catalog import Place
from app.models.trip import Trip, TripNote

log = logging.getLogger("planner.storage")

# Имя файла выдаёт сервер: 32 шестнадцатеричных знака и расширение. Всё остальное —
# не наш файл, и по такому имени ничего не отдаётся.
_FILENAME = re.compile(r"[0-9a-f]{32}\.jpg")


class InvalidImageError(ValueError):
    pass


def save_image(data: bytes, owner_id: uuid.UUID) -> str:
    """Проверяет, что это изображение, уменьшает и сохраняет как JPEG.

    Возвращает путь относительно корня сервера (например, /media/<owner>/<id>.jpg):
    клиент сам подставляет адрес сервера, поэтому ссылки переживают смену хоста.
    Перекодирование заодно отбрасывает EXIF с геометками и всё, что не является картинкой.
    """
    settings = get_settings()
    try:
        image = Image.open(io.BytesIO(data))
        image.load()
    except (UnidentifiedImageError, OSError) as exc:
        raise InvalidImageError("File is not a supported image") from exc

    # Поворот из EXIF применяется к пикселям до того, как метаданные будут отброшены.
    image = ImageOps.exif_transpose(image).convert("RGB")
    image.thumbnail((settings.image_max_side_px, settings.image_max_side_px))

    directory = settings.media_dir / str(owner_id)
    directory.mkdir(parents=True, exist_ok=True)
    filename = f"{uuid.uuid4().hex}.jpg"
    image.save(directory / filename, format="JPEG", quality=85, optimize=True)
    return f"{settings.media_url_prefix}/{owner_id}/{filename}"


def media_file(owner_id: uuid.UUID, filename: str) -> Path | None:
    """Путь к загруженному изображению либо None, если такого файла нет.
    Имя проверяется по образцу, поэтому выйти за пределы каталога изображений нельзя."""
    if not _FILENAME.fullmatch(filename):
        return None
    path = get_settings().media_dir / str(owner_id) / filename
    return path if path.is_file() else None


async def is_catalog_image(session: AsyncSession, url: str) -> bool:
    """Показано ли изображение в опубликованном месте каталога. Такие открыты всем,
    как и сам каталог; остальные — личные фотографии заметок."""
    shown = or_(Place.image_url == url, Place.images.contains([url]))
    return bool(await session.scalar(select(exists().where(Place.is_published.is_(True), shown))))


async def referenced_media(session: AsyncSession) -> set[str]:
    """Ссылки на изображения, которые сейчас где-то используются: в заметках (кроме
    удалённых), в местах каталога и на обложках поездок."""
    refs: set[str] = set()
    photos = func.jsonb_array_elements_text(TripNote.photos)
    refs.update(await session.scalars(select(photos).where(TripNote.deleted_at.is_(None))))
    refs.update(await session.scalars(select(func.jsonb_array_elements_text(Place.images))))
    refs.update(await session.scalars(select(Place.image_url).where(Place.image_url.is_not(None))))
    refs.update(
        await session.scalars(
            select(Trip.cover_url).where(Trip.cover_url.is_not(None), Trip.deleted_at.is_(None))
        )
    )
    return refs


async def remove_orphan_media(session: AsyncSession, now: datetime, grace: timedelta) -> int:
    """Удаляет изображения, на которые никто не ссылается. Возвращает число удалённых.

    Свежие файлы не трогаются: фотографию загружают раньше, чем сохраняют заметку или
    место, и какое-то время ссылки на неё законно нет нигде.
    """
    settings = get_settings()
    root = settings.media_dir
    if not root.is_dir():
        return 0
    referenced = await referenced_media(session)
    removed = 0
    for path in root.glob("*/*.jpg"):
        url = f"{settings.media_url_prefix}/{path.parent.name}/{path.name}"
        age = now.timestamp() - path.stat().st_mtime
        if url in referenced or age < grace.total_seconds():
            continue
        path.unlink(missing_ok=True)
        removed += 1
    for directory in root.iterdir():
        # Каталог пользователя, в котором ничего не осталось.
        if directory.is_dir() and not any(directory.iterdir()):
            directory.rmdir()
    if removed:
        log.info("orphan media removed: %d", removed)
    return removed
