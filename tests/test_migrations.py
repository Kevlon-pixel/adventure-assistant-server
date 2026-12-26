"""Миграции: одна цепочка, и собранная ими схема совпадает с моделями."""

from alembic.config import Config
from alembic.script import ScriptDirectory

from alembic import command
from tests.conftest import TEST_DATABASE_URL


def _config() -> Config:
    config = Config("alembic.ini")
    config.set_main_option("sqlalchemy.url", TEST_DATABASE_URL)
    return config


def test_models_match_the_migrated_schema():
    assert len(ScriptDirectory.from_config(_config()).get_heads()) == 1
    command.check(_config())
