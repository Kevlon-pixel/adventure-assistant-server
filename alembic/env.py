import asyncio
from logging.config import fileConfig

from geoalchemy2 import alembic_helpers
from sqlalchemy import pool, text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import create_async_engine

from alembic import context
from app.core.config import get_settings
from app.models import Base

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def _database_url() -> str:
    # Адрес базы берётся из настроек приложения (APP_DATABASE_URL), а не из alembic.ini,
    # чтобы миграции и сервер всегда смотрели в одну базу. Тесты передают свой адрес
    # через опцию sqlalchemy.url.
    return config.get_main_option("sqlalchemy.url") or get_settings().database_url


def run_migrations_offline() -> None:
    context.configure(
        url=_database_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        # Помощники GeoAlchemy скрывают служебные таблицы PostGIS и правильно
        # записывают в миграции геоколонки.
        include_object=alembic_helpers.include_object,
        process_revision_directives=alembic_helpers.writer,
        render_item=alembic_helpers.render_item,
    )
    with context.begin_transaction():
        context.run_migrations()


def _belongs_to_extension(connection: Connection, table: str) -> bool:
    # Alembic видит таблицы всех схем из search_path, поэтому и здесь имя ищется по видимости.
    return connection.scalar(
        text(
            "SELECT EXISTS (SELECT FROM pg_depend d JOIN pg_class c ON c.oid = d.objid"
            " WHERE d.classid = 'pg_class'::regclass AND d.deptype = 'e'"
            " AND c.relname = :table AND pg_table_is_visible(c.oid))"
        ),
        {"table": table},
    )


def do_run_migrations(connection: Connection) -> None:
    def include_object(obj, name, type_, reflected, compare_to) -> bool:
        # Таблицы расширений (PostGIS, а в образе postgis/postgis ещё topology и tiger) моделям не
        # принадлежат. Их узнаём по записи о владельце в самой базе: имена зависят от образа, а таблицу
        # приложения с похожим именем сравнение пропускать не должно.
        return not (type_ == "table" and reflected and _belongs_to_extension(connection, name))

    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        include_object=include_object,
        process_revision_directives=alembic_helpers.writer,
        render_item=alembic_helpers.render_item,
    )
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    connectable = create_async_engine(_database_url(), poolclass=pool.NullPool)
    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)
    await connectable.dispose()


def run_migrations_online() -> None:
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
