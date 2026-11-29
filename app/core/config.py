from functools import lru_cache
from pathlib import Path
from typing import Literal, Self

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Секрет подписи токенов для разработки. Он лежит в открытом репозитории, поэтому
# боевой сервер с ним запускаться не должен.
DEV_JWT_SECRET = "dev-secret-change-me-please-32bytes"


class Settings(BaseSettings):
    """Настройки приложения. Переопределяются переменными окружения с префиксом APP_."""

    model_config = SettingsConfigDict(env_file=".env", env_prefix="APP_", extra="ignore")

    # development — локальная разработка: послабления ниже допустимы.
    # production — сервер, доступный извне: без своего секрета он не запустится.
    environment: Literal["development", "production"] = "development"

    database_url: str = "postgresql+asyncpg://planner:planner@localhost:5433/planner"
    # Пустая строка отключает Redis: кэш становится внутрипроцессным (удобно в тестах).
    redis_url: str = "redis://localhost:6380/0"

    jwt_secret: str = DEV_JWT_SECRET
    jwt_algorithm: str = "HS256"
    access_ttl_min: int = 30
    refresh_ttl_days: int = 30
    # Сколько запросов входа, регистрации и обновления токенов разрешено за минуту
    # с одного адреса и сколько попыток входа — на одну почту. 0 отключает ограничение.
    auth_rate_limit_per_min: int = 20
    # Сколько запросов маршрута и подбора плана в минуту разрешено с одного адреса без входа:
    # приложением можно пользоваться гостем, а эти запросы нагружают сервер и маршрутизатор.
    # Вошедших ограничение не касается. 0 отключает его.
    guest_rate_limit_per_min: int = 120

    # Сайты, которым браузер разрешит обращаться к API. Мобильному приложению это не нужно.
    # В разработке список игнорируется: разрешены все.
    cors_origins: list[str] = []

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

    # Как часто удаляются изображения, на которые никто не ссылается, и сколько файл
    # должен пролежать, прежде чем его можно удалить: фотографию загружают раньше, чем
    # сохраняют заметку или место.
    media_cleanup_interval_h: int = 24
    media_orphan_grace_h: int = 24

    catalog_cache_ttl_s: int = 300
    route_cache_ttl_s: int = 7 * 24 * 3600

    @model_validator(mode="after")
    def refuse_dev_secret_in_production(self) -> Self:
        if self.environment == "production" and self.jwt_secret == DEV_JWT_SECRET:
            raise ValueError("APP_JWT_SECRET must be set in production: the default one is public")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
