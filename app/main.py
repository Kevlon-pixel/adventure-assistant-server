import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import APIRouter, FastAPI, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from prometheus_fastapi_instrumentator import Instrumentator
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.api.routes import auth, catalog, devices, routing, trips, uploads, users
from app.core.cache import close_cache, get_cache
from app.core.config import get_settings
from app.core.db import dispose_engine, get_sessionmaker
from app.core.errors import ConflictError, DomainError, InvalidError, NotFoundError
from app.services.routing import close_http

# Журнал приложения выводится рядом с журналом веб-сервера: без этой настройки
# сообщения уровня INFO не были бы видны.
logging.basicConfig(level=logging.INFO, format="%(levelname)s:     %(name)s - %(message)s")


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    # Фоновых задач здесь нет: напоминания и уборку изображений ведёт app.worker.
    yield
    await close_http()
    await close_cache()
    await dispose_engine()


# Ошибки предметной области превращаются в ответы здесь, в одном месте.
_ERROR_STATUS = {
    NotFoundError: status.HTTP_404_NOT_FOUND,
    ConflictError: status.HTTP_409_CONFLICT,
    InvalidError: status.HTTP_422_UNPROCESSABLE_CONTENT,
}


async def _domain_error(_: Request, error: DomainError) -> JSONResponse:
    code = _ERROR_STATUS.get(type(error), status.HTTP_400_BAD_REQUEST)
    return JSONResponse({"detail": str(error)}, status_code=code)


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(title="Travel Planner API", version="0.1.0", lifespan=lifespan)

    # Мобильному клиенту CORS не нужен; он для Swagger UI и возможной веб-панели.
    # В разработке открыт всем, на боевом сервере — только перечисленным сайтам.
    origins = ["*"] if settings.environment == "development" else settings.cors_origins
    app.add_middleware(CORSMiddleware, allow_origins=origins, allow_methods=["*"], allow_headers=["*"])

    app.add_exception_handler(DomainError, _domain_error)

    api = APIRouter(prefix="/api/v1")
    for module in (auth, users, catalog, trips, routing, uploads, devices):
        api.include_router(module.router)
    app.include_router(api)

    settings.media_dir.mkdir(parents=True, exist_ok=True)
    app.include_router(uploads.media_router, prefix=settings.media_url_prefix)

    @app.get("/health", tags=["service"])
    async def health() -> JSONResponse:
        """Состояние сервера и того, от чего он зависит. Без базы сервер не работает — ответ
        503; без кэша работает медленнее — ответ 200 с пометкой."""
        database = await _database_alive()
        cache = await get_cache().ping()
        body = {
            "status": "ok" if database and cache else "degraded" if database else "unavailable",
            "database": "ok" if database else "unavailable",
            "cache": "ok" if cache else "unavailable",
        }
        code = status.HTTP_200_OK if database else status.HTTP_503_SERVICE_UNAVAILABLE
        return JSONResponse(body, status_code=code)

    # Метрики запросов для Prometheus: число, длительность, коды ответов по обработчикам.
    Instrumentator(excluded_handlers=["/health", "/metrics"]).instrument(app).expose(
        app, endpoint="/metrics", include_in_schema=False
    )

    return app


async def _database_alive() -> bool:
    try:
        async with get_sessionmaker()() as session:
            await session.execute(text("SELECT 1"))
        return True
    except (SQLAlchemyError, OSError):
        return False


app = create_app()
