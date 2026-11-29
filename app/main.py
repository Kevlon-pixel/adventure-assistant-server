import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
from fastapi import APIRouter, FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from app.api.routes import auth, catalog, devices, routing, trips, uploads, users
from app.core.cache import close_cache
from app.core.config import get_settings
from app.core.db import dispose_engine, get_sessionmaker
from app.services.push import FcmSender
from app.services.reminders import send_due_reminders
from app.services.routing import close_http

# Журнал приложения выводится рядом с журналом веб-сервера: без этой настройки
# сообщения уровня INFO (например, «напоминания включены») не были бы видны.
logging.basicConfig(level=logging.INFO, format="%(levelname)s:     %(name)s - %(message)s")
log = logging.getLogger("planner")


async def _reminder_loop(sender: FcmSender) -> None:
    """Периодически отправляет напоминания о близких событиях. Сбой одной проверки
    не останавливает цикл: следующая начнётся по расписанию."""
    settings = get_settings()
    lead = timedelta(minutes=settings.reminder_lead_min)
    while True:
        try:
            async with get_sessionmaker()() as session:
                sent = await send_due_reminders(session, sender, datetime.now(UTC), lead)
            if sent:
                log.info("reminders sent: %d", sent)
        except Exception:
            log.exception("reminder check failed")
        await asyncio.sleep(settings.reminder_poll_s)


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    reminders: asyncio.Task | None = None
    push_http: httpx.AsyncClient | None = None
    credentials = Path(settings.firebase_credentials_file) if settings.firebase_credentials_file else None
    if credentials is not None and credentials.is_file():
        push_http = httpx.AsyncClient(timeout=10)
        reminders = asyncio.create_task(_reminder_loop(FcmSender.from_file(credentials, push_http)))
        log.info("push reminders enabled")
    else:
        # Без ключа Firebase сервер работает как обычно, просто никому не напоминает.
        log.info("push reminders disabled: no firebase credentials")

    yield

    if reminders is not None:
        reminders.cancel()
        with suppress(asyncio.CancelledError):
            await reminders
    if push_http is not None:
        await push_http.aclose()
    await close_http()
    await close_cache()
    await dispose_engine()


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(title="Travel Planner API", version="0.1.0", lifespan=lifespan)

    # Мобильному клиенту CORS не нужен; открыт для Swagger UI и возможной веб-панели.
    app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

    api = APIRouter(prefix="/api/v1")
    for module in (auth, users, catalog, trips, routing, uploads, devices):
        api.include_router(module.router)
    app.include_router(api)

    settings.media_dir.mkdir(parents=True, exist_ok=True)
    app.mount(settings.media_url_prefix, StaticFiles(directory=settings.media_dir), name="media")

    @app.get("/health", tags=["service"])
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    return app


app = create_app()
