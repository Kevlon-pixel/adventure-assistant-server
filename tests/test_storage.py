"""Загруженные изображения: кто их видит и когда они удаляются."""

import io
import os
import struct
import uuid
import zlib
from datetime import UTC, datetime, timedelta

import pytest
from PIL import Image

from app.core.config import get_settings
from app.core.db import get_sessionmaker
from app.services.storage import remove_orphan_media

GRACE = timedelta(hours=24)


def png_bytes() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (40, 30), (200, 120, 40)).save(buffer, format="PNG")
    return buffer.getvalue()


async def upload(client, account) -> str:
    files = {"file": ("photo.png", png_bytes(), "image/png")}
    response = await client.post("/uploads/images", files=files, headers=account.headers)
    assert response.status_code == 201, response.text
    return response.json()["url"]


def stored(url: str):
    return get_settings().media_dir / url.removeprefix("/media/")


def age(url: str, hours: int) -> None:
    """Делает файл «старым»: уборка не трогает только что загруженное."""
    moment = (datetime.now(UTC) - timedelta(hours=hours)).timestamp()
    os.utime(stored(url), (moment, moment))


async def cleanup() -> int:
    async with get_sessionmaker()() as session:
        return await remove_orphan_media(session, datetime.now(UTC), GRACE)


async def test_catalog_images_are_open_to_guests(client, make_account, make_place):
    moderator = await make_account()
    shown, hidden, note_photo = [await upload(client, moderator) for _ in range(3)]
    await make_place("Музей янтаря", 54.722, 20.5235, image_url=shown, images=[shown])
    await make_place("Черновик", 54.72, 20.52, image_url=hidden, is_published=False)

    # Каталог открыт без входа — значит, и фотографии его мест.
    assert (await client.get(f"http://test{shown}")).status_code == 200
    # Фотография скрытого места и личный снимок без входа не отдаются.
    assert (await client.get(f"http://test{hidden}")).status_code == 401
    assert (await client.get(f"http://test{note_photo}")).status_code == 401


async def test_images_are_served_only_to_signed_in_users(client, make_account):
    owner, other = await make_account(), await make_account()
    url = await upload(client, owner)

    assert (await client.get(f"http://test{url}")).status_code == 401
    assert (await client.get(f"http://test{url}", headers=owner.headers)).status_code == 200
    # Фотография места каталога нужна всем, поэтому чужое изображение вошедшему отдаётся.
    served = await client.get(f"http://test{url}", headers=other.headers)
    assert served.status_code == 200
    assert served.headers["content-type"] == "image/jpeg"
    assert "immutable" in served.headers["cache-control"]


async def test_only_server_issued_names_are_served(client, make_account):
    account = await make_account()
    await upload(client, account)
    base = f"http://test/media/{account.id}"
    for name in ("missing.jpg", "0" * 32 + ".jpg", "..%2F..%2Fpyproject.toml", "a" * 32 + ".png"):
        assert (await client.get(f"{base}/{name}", headers=account.headers)).status_code == 404
    assert (
        await client.get("http://test/media/not-a-uuid/x.jpg", headers=account.headers)
    ).status_code == 422


async def test_cleanup_removes_only_old_unreferenced_images(client, make_account, make_place):
    account = await make_account()
    in_note, in_place, orphan, fresh = [await upload(client, account) for _ in range(4)]
    trip_id, note_id = str(uuid.uuid4()), str(uuid.uuid4())
    now = datetime.now(UTC).isoformat()
    pushed = await client.post(
        "/sync",
        json={
            "trips": [
                {
                    "id": trip_id,
                    "title": "Поездка",
                    "start_date": "2027-05-01",
                    "end_date": "2027-05-02",
                    "updated_at": now,
                }
            ],
            "notes": [
                {
                    "id": note_id,
                    "trip_id": trip_id,
                    "text": "",
                    "photos": [in_note],
                    "created_at": now,
                    "updated_at": now,
                }
            ],
        },
        headers=account.headers,
    )
    assert pushed.status_code == 200 and pushed.json()["rejected"] == []
    await make_place("Музей янтаря", 54.72, 20.52, image_url=in_place)
    for url in (in_note, in_place, orphan):
        age(url, hours=48)

    assert await cleanup() == 1

    assert stored(in_note).exists() and stored(in_place).exists()
    assert not stored(orphan).exists()
    # Свежий файл остаётся: заметку с ним могли ещё не сохранить.
    assert stored(fresh).exists()

    # Заметку удалили — её фотография больше никому не нужна.
    later = (datetime.now(UTC) + timedelta(seconds=5)).isoformat()
    await client.post(
        "/sync",
        json={
            "notes": [
                {
                    "id": note_id,
                    "trip_id": trip_id,
                    "text": "",
                    "photos": [in_note],
                    "created_at": now,
                    "updated_at": later,
                    "deleted_at": later,
                }
            ]
        },
        headers=account.headers,
    )
    assert await cleanup() == 1
    assert not stored(in_note).exists()
    assert stored(in_place).exists()


def png_header(width: int, height: int) -> bytes:
    """Заголовок PNG без самих пикселей: до их чтения дойти не должно."""

    def chunk(kind: bytes, body: bytes) -> bytes:
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))

    size = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", size) + chunk(b"IDAT", b"") + chunk(b"IEND", b"")


@pytest.mark.parametrize("size", [(8063, 8063), (12000, 12000), (30000, 30000)])
async def test_image_with_too_many_pixels_is_refused(client, make_account, size):
    account = await make_account()
    files = {"file": ("photo.png", png_header(*size), "image/png")}
    response = await client.post("/uploads/images", files=files, headers=account.headers)
    assert response.status_code == 413
    assert response.json() == {"detail": "Image is too large"}


async def test_formats_that_need_more_memory_have_a_lower_limit(client, make_account):
    account = await make_account()
    for size, status in (((5200, 5000), 413), ((400, 300), 201)):
        buffer = io.BytesIO()
        Image.new("RGB", size).save(buffer, format="WEBP")
        files = {"file": ("photo.webp", buffer.getvalue(), "image/webp")}
        response = await client.post("/uploads/images", files=files, headers=account.headers)
        assert response.status_code == status


async def test_large_photo_is_reduced_and_turned(client, make_account):
    account = await make_account()
    photo = Image.new("RGB", (5000, 3000), (200, 40, 40))
    photo.paste((40, 40, 200), (2500, 0, 5000, 3000))
    exif = Image.Exif()
    exif[0x0112] = 6  # снято боком: при показе повернуть на 90° по часовой стрелке
    buffer = io.BytesIO()
    photo.save(buffer, format="JPEG", exif=exif)
    files = {"file": ("photo.jpg", buffer.getvalue(), "image/jpeg")}
    response = await client.post("/uploads/images", files=files, headers=account.headers)
    assert response.status_code == 201

    saved = Image.open(stored(response.json()["url"]))
    assert saved.size == (1229, 2048)
    # Левая половина снимка оказалась наверху.
    assert saved.getpixel((600, 100))[0] > 150 and saved.getpixel((600, 1900))[2] > 150


async def test_photos_of_a_deleted_trip_wait_for_its_return(client, make_account):
    account = await make_account()
    photo = await upload(client, account)
    age(photo, hours=24 * 400)
    now = datetime.now(UTC)
    trip = {
        "id": str(uuid.uuid4()),
        "title": "Поездка",
        "start_date": "2027-05-01",
        "end_date": "2027-05-02",
        "updated_at": now.isoformat(),
    }
    note = {
        "id": str(uuid.uuid4()),
        "trip_id": trip["id"],
        "photos": [photo],
        "created_at": now.isoformat(),
        "updated_at": now.isoformat(),
    }
    moment = (now + timedelta(seconds=5)).isoformat()
    for body in (
        {"trips": [trip], "notes": [note]},
        {"trips": [trip | {"updated_at": moment, "deleted_at": moment}]},
    ):
        response = await client.post("/sync", json=body, headers=account.headers)
        assert response.status_code == 200 and response.json()["rejected"] == []

    # Устройство, бывшее без сети, может прислать правку поездки когда угодно.
    await cleanup()
    assert stored(photo).exists()


async def test_health_and_metrics(client):
    health = await client.get("http://test/health")
    assert health.status_code == 200
    assert health.json() == {"status": "ok", "database": "ok", "cache": "ok"}

    await client.get("/categories")
    metrics = await client.get("http://test/metrics")
    assert metrics.status_code == 200
    assert "http_requests_total" in metrics.text
    assert "/api/v1/categories" in metrics.text
