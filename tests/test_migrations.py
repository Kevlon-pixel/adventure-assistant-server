"""Миграции: одна цепочка, собранная ими схема совпадает с моделями, поездки переживают
добавление столбца."""

import uuid

from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import text

from alembic import command
from app.core.db import get_sessionmaker
from tests.conftest import TEST_DATABASE_URL
from tests.test_repairs import migrate
from tests.test_sync import now_iso, sync, trip_payload


def _config() -> Config:
    config = Config("alembic.ini")
    config.set_main_option("sqlalchemy.url", TEST_DATABASE_URL)
    return config


def test_models_match_the_migrated_schema():
    assert len(ScriptDirectory.from_config(_config()).get_heads()) == 1
    command.check(_config())


async def test_items_are_found_by_place_through_an_index():
    async with get_sessionmaker()() as session:
        indexes = await session.scalars(
            text("SELECT indexdef FROM pg_indexes WHERE tablename = 'trip_items'")
        )
        assert any(line.endswith("(place_id)") for line in indexes)


async def test_trips_survive_the_archived_column(client, make_account):
    account = await make_account()
    trip = trip_payload(archived=True, updated_at=now_iso(-50))
    before = (await sync(client, account, trips=[trip]))["cursor"]
    try:
        await migrate(command.downgrade, "0014")
        async with get_sessionmaker()() as session:
            columns = await session.scalars(
                text("SELECT column_name FROM information_schema.columns WHERE table_name = 'trips'")
            )
            assert "archived" not in set(columns)
            assert await session.scalar(text("SELECT id FROM trips")) == uuid.UUID(trip["id"])
    finally:
        await migrate(command.upgrade, "head")

    # Прежняя поездка — не в архиве, и номер изменения у неё тот же.
    result = await sync(client, account)
    assert [(t["id"], t["archived"]) for t in result["trips"]] == [(trip["id"], False)]
    assert result["cursor"] == before
