import logging
import math
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import APIRouter, FastAPI, Request, status
from fastapi.encoders import jsonable_encoder
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from prometheus_fastapi_instrumentator import Instrumentator
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.api.routes import (
    areas,
    auth,
    catalog,
    destinations,
    devices,
    routing,
    trip_plan,
    trips,
    uploads,
    users,
)
from app.core.cache import close_cache, get_cache
from app.core.config import get_settings
from app.core.db import dispose_engine, get_sessionmaker
from app.core.errors import (
    ConflictError,
    DomainError,
    InvalidError,
    LimitedError,
    NotFoundError,
    OverloadedError,
    TooManyRequestsError,
)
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
    TooManyRequestsError: status.HTTP_429_TOO_MANY_REQUESTS,
    OverloadedError: status.HTTP_503_SERVICE_UNAVAILABLE,
}


async def _domain_error(_: Request, error: DomainError) -> JSONResponse:
    code = _ERROR_STATUS.get(type(error), status.HTTP_400_BAD_REQUEST)
    headers = {"Retry-After": str(error.retry_after_s)} if isinstance(error, LimitedError) else None
    return JSONResponse({"detail": str(error)}, status_code=code, headers=headers)


# Глубже этого уровня отклонённое значение в ответ не попадает.
_MAX_INPUT_DEPTH = 50


def _json_safe(value: Any, depth: int = 0) -> Any:
    """Копия значения, которую можно записать в JSON: нечисла становятся `null`,
    незаписываемые символы — знаком замены."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, str):
        return value.encode("utf-8", "replace").decode("utf-8")
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    if isinstance(value, dict | list | tuple):
        if depth >= _MAX_INPUT_DEPTH:
            return None
        if isinstance(value, dict):
            return {_json_safe(k, depth + 1): _json_safe(v, depth + 1) for k, v in value.items()}
        return [_json_safe(item, depth + 1) for item in value]
    return value


async def _validation_error(request: Request, error: RequestValidationError) -> JSONResponse:
    """Стандартный ответ 422. Он повторяет отклонённое значение, а разбор JSON пропускает и то,
    что обратно не записать: NaN, 1e400, половину суррогатной пары. Тогда значение очищается."""
    try:
        return await request_validation_exception_handler(request, error)
    except (ValueError, RecursionError):
        detail = jsonable_encoder(_json_safe(error.errors()))
        return JSONResponse({"detail": detail}, status_code=status.HTTP_422_UNPROCESSABLE_CONTENT)


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(title="Travel Planner API", version="0.1.0", lifespan=lifespan)

    # Мобильному клиенту CORS не нужен; он для Swagger UI и возможной веб-панели.
    # В разработке открыт всем, на боевом сервере — только перечисленным сайтам.
    origins = ["*"] if settings.environment == "development" else settings.cors_origins
    app.add_middleware(CORSMiddleware, allow_origins=origins, allow_methods=["*"], allow_headers=["*"])

    app.add_exception_handler(DomainError, _domain_error)
    app.add_exception_handler(RequestValidationError, _validation_error)

    api = APIRouter(prefix="/api/v1")
    for module in (auth, users, catalog, destinations, areas, trips, routing, trip_plan, uploads, devices):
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
