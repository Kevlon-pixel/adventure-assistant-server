from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Настройки приложения. Переопределяются переменными окружения с префиксом APP_."""

    model_config = SettingsConfigDict(env_file=".env", env_prefix="APP_", extra="ignore")

    database_url: str = "postgresql+asyncpg://planner:planner@localhost:5433/planner"
    # Пустая строка отключает Redis: кэш становится внутрипроцессным (удобно в тестах).
    redis_url: str = "redis://localhost:6380/0"

    jwt_secret: str = "dev-secret-change-me-please-32bytes"
    jwt_algorithm: str = "HS256"
    access_ttl_min: int = 30
    refresh_ttl_days: int = 30

    # Адреса OSRM по профилям. Пустое значение — профиль считается по прямой.
    osrm_foot_url: str = ""
    osrm_car_url: str = ""
    osrm_timeout_s: float = 5.0

    media_dir: Path = Path("media")
    media_url_prefix: str = "/media"
    max_upload_mb: int = 10
    image_max_side_px: int = 2048

    # Файл ключа сервисного аккаунта Firebase. Пусто или файла нет — уведомления не отправляются.
    firebase_credentials_file: str = ""
    # За сколько минут до начала пункта расписания отправляется напоминание.
    reminder_lead_min: int = 30
    # Как часто сервер проверяет, не пора ли о чём-то напомнить, секунды.
    reminder_poll_s: int = 60

    catalog_cache_ttl_s: int = 300
    route_cache_ttl_s: int = 7 * 24 * 3600


@lru_cache
def get_settings() -> Settings:
    return Settings()
