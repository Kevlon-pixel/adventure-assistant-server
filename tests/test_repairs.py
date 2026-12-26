"""Миграция 0012 исправляет строки, испорченные до проверок в API."""

import asyncio
import uuid

from alembic.config import Config
from sqlalchemy import JSON

from alembic import command
from app.core.db import dispose_engine, get_sessionmaker
from app.models import Place, User
from tests.conftest import TEST_DATABASE_URL


async def migrate(step, revision: str) -> None:
    config = Config("alembic.ini")
    config.set_main_option("sqlalchemy.url", TEST_DATABASE_URL)
    # Прежние соединения помнят старый вид таблиц.
    await dispose_engine()
    # У миграций свой цикл событий, поэтому им нужен отдельный поток.
    await asyncio.to_thread(step, config, revision)


async def test_damaged_rows_are_repaired(make_account, make_place):
    damaged = await make_account(interests=["park", "test_gone", "museum"])
    intact = await make_account(interests=["museum", "castle"])
    broken = await make_place("Музей янтаря", 54.722, 20.5226, images=JSON.NULL)
    whole = await make_place("Собор", 54.7065, 20.512, images=["/media/a.jpg"])
    try:
        await migrate(command.downgrade, "0011")
    finally:
        await migrate(command.upgrade, "head")

    async with get_sessionmaker()() as session:
        assert (await session.get(User, uuid.UUID(damaged.id))).interests == ["park", "museum"]
        assert (await session.get(User, uuid.UUID(intact.id))).interests == ["museum", "castle"]
        assert (await session.get(Place, uuid.UUID(broken))).images == []
        assert (await session.get(Place, uuid.UUID(whole))).images == ["/media/a.jpg"]
