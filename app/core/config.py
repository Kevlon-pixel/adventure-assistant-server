import json
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Any, Literal, Self

import shapely
from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

# Секрет подписи токенов для разработки. Он лежит в открытом репозитории, поэтому
# боевой сервер с ним запускаться не должен.
DEV_JWT_SECRET = "dev-secret-change-me-please-32bytes"

# Текстовые настройки, без которых сервер не работает: пустая строка у них — «не задано».
_NEVER_EMPTY = {"database_url", "jwt_secret", "jwt_algorithm"}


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
    cors_origins: Annotated[list[str], NoDecode] = []

    # Адреса своего OSRM по профилям. Пустое значение — профиль обслуживает внешний сервер.
    osrm_foot_url: str = ""
    osrm_car_url: str = ""
    osrm_timeout_s: float = 5.0
    # Область, которую покрывает карта своего OSRM: многоугольник WKT, долгота и широта.
    # Пусто — Калининградская область.
    osrm_region: str = ""

    # Внешний OSRM для остального мира — сервер FOSSGIS. Его условия: не больше запроса в секунду,
    # одно соединение, понятный User-Agent (контакт — source_contact) и подпись источника.
    external_routing_enabled: bool = True
    external_routing_foot_url: str = "https://routing.openstreetmap.de/routed-foot"
    external_routing_car_url: str = "https://routing.openstreetmap.de/routed-car"
    external_routing_attribution: str = "© OpenStreetMap contributors, FOSSGIS"
    # Пауза между запросами, общая для всех процессов; запас сверх секунды — на задержки сети.
    external_routing_interval_s: float = Field(default=1.1, ge=0)
    external_routing_timeout_s: float = Field(default=5.0, gt=0)
    # Сколько запрос ждёт своей очереди, прежде чем получить приближённый маршрут.
    external_routing_max_wait_s: float = Field(default=3.0, ge=0)
    # Сколько не обращаться к серверу после отказа или таймаута.
    external_routing_cooldown_s: int = Field(default=30, ge=1)

    # Адрес точки на карте — сервер Nominatim. Публичный (nominatim.openstreetmap.org) выключен, пока
    # владелец сервера не прочитал его условия и не согласился с ними сам: этого они требуют прямо.
    # https://operations.osmfoundation.org/policies/nominatim/
    geocoding_enabled: bool = False
    geocoding_url: str = "https://nominatim.openstreetmap.org"
    geocoding_attribution: str = "© OpenStreetMap contributors"
    # Пауза между запросами, общая для всех процессов: публичный сервер разрешает один в секунду.
    geocoding_interval_s: float = Field(default=1.1, ge=0)
    # Очередь и сам запрос вместе укладываются в 4 секунды: пользователь ждёт адрес на экране.
    geocoding_max_wait_s: float = Field(default=1.5, ge=0)
    geocoding_timeout_s: float = Field(default=2.5, gt=0)
    # Сколько не обращаться к серверу после отказа или таймаута.
    geocoding_cooldown_s: int = Field(default=15, ge=1)
    geocoding_cache_ttl_s: int = Field(default=30 * 24 * 3600, ge=1)

    # Точка дальше этого от ближайшей дороги считается непокрытой картой.
    route_max_snap_m: float = 1000.0
    # Предел суммы расстояний по прямой: длиннее за день не пройти и не проехать, такой
    # маршрут всегда приближённый.
    route_max_foot_km: float = 50.0
    route_max_car_km: float = 1000.0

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

    # Открытые источники мест: Overpass (OpenStreetMap), Wikidata и Википедия.
    # Адрес или почта владельца сервера: попадает в User-Agent. С ним Викимедиа разрешает
    # 200 запросов в минуту, без него — 10, и сервер сам держится нужного темпа.
    source_contact: str = ""
    # Серверы Overpass по порядку: следующий пробуется, когда предыдущий не ответил.
    # Годятся только серверы с картой всего мира.
    overpass_urls: Annotated[list[str], NoDecode] = [
        "https://overpass-api.de/api/interpreter",
        "https://overpass.private.coffee/api/interpreter",
    ]
    wikidata_url: str = "https://www.wikidata.org/w/api.php"
    wikidata_sparql_url: str = "https://query.wikidata.org/sparql"
    wikipedia_url: str = "https://ru.wikipedia.org/w/api.php"
    overpass_timeout_s: int = 90
    # Столько же даёт на запрос сама Wikidata.
    wikidata_timeout_s: int = 60
    wikipedia_timeout_s: int = 30
    # Пауза между запросами к одному серверу Overpass: 9 с — не больше 9600 запросов в сутки.
    overpass_interval_s: float = 9.0
    wikimedia_rate_per_min: int = 200
    wikimedia_anonymous_rate_per_min: int = 10

    # Загрузка мест города по запросу: сколько областей загружается разом (на все процессы
    # вместе), как часто процесс заглядывает в очередь и через сколько секунд без признаков
    # жизни загрузку подхватывает другой процесс.
    area_max_parallel: int = Field(default=2, ge=1, le=5)
    area_poll_s: float = 2.0
    area_lease_s: int = 120
    # Временный сбой: сколько всего попыток и пауза между ними, которая каждый раз удваивается.
    area_max_attempts: int = 5
    area_retry_base_s: int = 30
    area_retry_max_s: int = 1800
    # Если мест найдено меньше, радиус один раз увеличивается вдвое.
    area_min_places: int = 10
    # Через сколько дней выбранная снова область загружается заново.
    area_refresh_days: int = 60
    # Сколько областей может ждать загрузки. Сколько загрузок в час может начать один адрес без
    # входа и один вошедший пользователь; 0 отключает ограничение.
    area_queue_max: int = 50
    area_guest_limit_per_hour: int = 20
    area_user_limit_per_hour: int = 60

    catalog_cache_ttl_s: int = 300
    route_cache_ttl_s: int = Field(default=7 * 24 * 3600, ge=1)
    # Через сколько дней маршрут, сохранённый в базе, строится заново.
    route_ttl_days: int = Field(default=30, ge=1)

    @model_validator(mode="before")
    @classmethod
    def skip_empty(cls, data: dict[str, Any]) -> dict[str, Any]:
        """Пустая строка в .env («APP_CORS_ORIGINS=») — настройка не задана. У остальных текстовых
        настроек пустая строка — само значение: так отключают, например, Redis."""
        return {
            name: value
            for name, value in data.items()
            if value != ""
            or name not in cls.model_fields
            or (cls.model_fields[name].annotation is str and name not in _NEVER_EMPTY)
        }

    @field_validator("cors_origins", "overpass_urls", mode="before")
    @classmethod
    def parse_list(cls, value: Any) -> Any:
        # Списки разбираются здесь, а не при чтении окружения: там пустая строка уже ошибка.
        return json.loads(value) if isinstance(value, str) else value

    @field_validator("osrm_region")
    @classmethod
    def check_region(cls, value: str) -> str:
        region = shapely.from_wkt(value, on_invalid="ignore") if value else None
        if value and (region is None or region.geom_type not in ("Polygon", "MultiPolygon")):
            raise ValueError("APP_OSRM_REGION must be a WKT polygon")
        return value

    @model_validator(mode="after")
    def refuse_dev_secret_in_production(self) -> Self:
        if self.environment == "production" and self.jwt_secret == DEV_JWT_SECRET:
            raise ValueError("APP_JWT_SECRET must be set in production: the default one is public")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
