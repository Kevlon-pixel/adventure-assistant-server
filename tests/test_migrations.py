"""Миграции: одна цепочка, и собранная ими схема совпадает с моделями."""

from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import text

from alembic import command
from app.core.db import get_sessionmaker
from tests.conftest import TEST_DATABASE_URL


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
