import os
import tempfile
import uuid
from collections.abc import AsyncIterator

# Настройки подменяются до первого импорта приложения: тесты работают с отдельной базой,
# кэшем в памяти и без маршрутизатора.
TEST_DATABASE_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+asyncpg://planner:planner@localhost:5433/planner_test"
)
os.environ["APP_DATABASE_URL"] = TEST_DATABASE_URL
os.environ["APP_REDIS_URL"] = ""
os.environ["APP_OSRM_FOOT_URL"] = ""
os.environ["APP_OSRM_CAR_URL"] = ""
os.environ["APP_EXTERNAL_ROUTING_ENABLED"] = "false"
os.environ["APP_GEOCODING_ENABLED"] = "false"
os.environ["APP_FIREBASE_CREDENTIALS_FILE"] = ""
# Тесты регистрируют десятки пользователей подряд; ограничение частоты включается
# только в тесте, который его проверяет.
os.environ["APP_AUTH_RATE_LIMIT_PER_MIN"] = "0"
os.environ["APP_GUEST_RATE_LIMIT_PER_MIN"] = "0"
os.environ["APP_MEDIA_DIR"] = tempfile.mkdtemp(prefix="planner-media-")

import pytest  # noqa: E402
from alembic.config import Config  # noqa: E402
from httpx import ASGITransport, AsyncClient  # noqa: E402
from sqlalchemy import NullPool, func, select, text, update  # noqa: E402
from sqlalchemy.ext.asyncio import create_async_engine  # noqa: E402

from alembic import command  # noqa: E402
from app.core.cache import close_cache  # noqa: E402
from app.core.db import dispose_engine, get_sessionmaker  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Place, Role, User  # noqa: E402

# Ключ блокировки на всё время прогона; ключи 760_001 и дальше занимает само приложение.
_RUN_LOCK = 750_001


@pytest.fixture(scope="session", autouse=True)
async def database_lock() -> AsyncIterator[None]:
    """Занимает базу: второй одновременный прогон стирал бы данные первого и пересоздавал схему
    у него под руками. Блокировку снимает и обрыв соединения, поэтому она не застревает."""
    engine = create_async_engine(TEST_DATABASE_URL, isolation_level="AUTOCOMMIT", poolclass=NullPool)
    async with engine.connect() as connection:
        if not await connection.scalar(select(func.pg_try_advisory_lock(_RUN_LOCK))):
            name = engine.url.database
            pytest.exit(
                f"База {name} занята другим прогоном pytest. Дождитесь его конца"
                " или задайте свою базу в TEST_DATABASE_URL.",
                returncode=pytest.ExitCode.USAGE_ERROR,
            )
        yield


@pytest.fixture(scope="session", autouse=True)
def migrated_database(database_lock: None) -> None:
    """Схема создаётся теми же миграциями, что и в бою, — заодно они проверяются."""
    config = Config("alembic.ini")
    config.set_main_option("sqlalchemy.url", TEST_DATABASE_URL)
    command.downgrade(config, "base")
    command.upgrade(config, "head")


@pytest.fixture(autouse=True)
async def clean_state() -> AsyncIterator[None]:
    yield
    async with get_sessionmaker()() as session:
        # Справочник категорий наполняется миграцией и между тестами сохраняется.
        await session.execute(
            text(
                "TRUNCATE users, places, trips, trip_items, trip_notes, routes, devices, reminders_sent,"
                " user_sessions, destinations, destination_names, areas, hotels, source_slots"
                " RESTART IDENTITY CASCADE"
            )
        )
        await session.execute(text("DELETE FROM categories WHERE slug LIKE 'test_%'"))
        await session.commit()
    await close_cache()


@pytest.fixture(scope="session", autouse=True)
async def shutdown() -> AsyncIterator[None]:
    yield
    await dispose_engine()


@pytest.fixture
async def client() -> AsyncIterator[AsyncClient]:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test/api/v1") as c:
        yield c


class Account:
    """Зарегистрированный пользователь с готовыми заголовками авторизации."""

    def __init__(self, user_id: str, email: str, access: str, refresh: str) -> None:
        self.id = user_id
        self.email = email
        self.access = access
        self.refresh = refresh
        self.headers = {"Authorization": f"Bearer {access}"}


@pytest.fixture
def make_account(client: AsyncClient):
    async def factory(role: Role = Role.user, interests: list[str] | None = None) -> Account:
        email = f"{uuid.uuid4().hex[:12]}@example.com"
        response = await client.post(
            "/auth/register",
            json={"email": email, "password": "correct-horse", "display_name": "Тест"},
        )
        assert response.status_code == 201, response.text
        body = response.json()
        if role is not Role.user or interests:
            async with get_sessionmaker()() as session:
                values: dict = {"role": role}
                if interests:
                    values["interests"] = interests
                await session.execute(update(User).where(User.email == email).values(**values))
                await session.commit()
        return Account(
            body["user"]["id"], email, body["tokens"]["access_token"], body["tokens"]["refresh_token"]
        )

    return factory


@pytest.fixture
def make_place():
    """Создаёт место напрямую в базе, минуя API и права."""

    async def factory(
        name: str,
        lat: float,
        lon: float,
        category: str = "museum",
        popularity: float = 0.5,
        **extra,
    ) -> str:
        async with get_sessionmaker()() as session:
            category_id = await session.scalar(
                text("SELECT id FROM categories WHERE slug = :slug"), {"slug": category}
            )
            place = Place(
                name=name,
                category_id=category_id,
                location=f"SRID=4326;POINT({lon} {lat})",
                popularity=popularity,
                **extra,
            )
            session.add(place)
            await session.commit()
            return str(place.id)

    return factory
