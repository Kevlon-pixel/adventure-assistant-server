from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import APIRouter, FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from app.api.routes import auth, catalog, routing, trips, uploads, users
from app.core.cache import close_cache
from app.core.config import get_settings
from app.core.db import dispose_engine
from app.services.routing import close_http


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    yield
    await close_http()
    await close_cache()
    await dispose_engine()


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(title="Travel Planner API", version="0.1.0", lifespan=lifespan)

    # Мобильному клиенту CORS не нужен; открыт для Swagger UI и возможной веб-панели.
    app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

    api = APIRouter(prefix="/api/v1")
    for module in (auth, users, catalog, trips, routing, uploads):
        api.include_router(module.router)
    app.include_router(api)

    settings.media_dir.mkdir(parents=True, exist_ok=True)
    app.mount(settings.media_url_prefix, StaticFiles(directory=settings.media_dir), name="media")

    @app.get("/health", tags=["service"])
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    return app


app = create_app()
