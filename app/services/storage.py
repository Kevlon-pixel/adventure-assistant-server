import io
import uuid

from PIL import Image, ImageOps, UnidentifiedImageError

from app.core.config import get_settings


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
