"""Что docker-compose.yml открывает наружу и как сервисы переживают сбой."""

from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from app.core.config import Settings

SERVICES = yaml.safe_load((Path(__file__).parent.parent / "docker-compose.yml").read_text("utf-8"))[
    "services"
]


def test_only_the_server_is_reachable_from_the_network():
    ports = {name: service["ports"] for name, service in SERVICES.items() if "ports" in service}
    assert ports == {"db": ["127.0.0.1:5433:5432"], "redis": ["127.0.0.1:6380:6379"], "api": ["8000:8000"]}


def test_every_service_restarts_after_a_failure():
    osrm = {name for name in SERVICES if name.startswith("osrm-")}
    assert {SERVICES[name].get("restart") for name in SERVICES.keys() - osrm} == {"unless-stopped"}
    # Без графов дорог OSRM не запустится никогда: по кругу его не перезапускают.
    assert {SERVICES[name].get("restart") for name in osrm} == {"on-failure:5"}


def test_container_settings_exist():
    environment = SERVICES["api"]["environment"]
    assert "APP_CORS_ORIGINS" in environment
    # Опечатка в имени осталась бы незамеченной: лишние переменные сервер пропускает.
    assert {name.removeprefix("APP_").lower() for name in environment} <= Settings.model_fields.keys()


def test_empty_line_in_env_means_not_set(monkeypatch):
    names = [name for name, value in SERVICES["api"]["environment"].items() if value is None]
    for name in names:
        monkeypatch.delenv(name, raising=False)
    defaults = Settings(_env_file=None)
    for name in names:
        monkeypatch.setenv(name, "")
    settings = Settings(_env_file=None)
    assert settings.cors_origins == []
    for name in names:
        field = name.removeprefix("APP_").lower()
        # У текстовых настроек пустая строка — допустимое значение.
        if not isinstance(getattr(defaults, field), str):
            assert getattr(settings, field) == getattr(defaults, field), name

    monkeypatch.setenv("APP_CORS_ORIGINS", '["https://example.com"]')
    assert Settings(_env_file=None).cors_origins == ["https://example.com"]
    monkeypatch.setenv("APP_CORS_ORIGINS", "https://example.com")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


@pytest.mark.parametrize("name", ["database_url", "jwt_secret", "jwt_algorithm"])
def test_empty_vital_setting_means_not_set(monkeypatch, name):
    monkeypatch.setenv(f"APP_{name.upper()}", "")
    assert getattr(Settings(_env_file=None), name) == Settings.model_fields[name].default


def test_empty_secret_is_refused_in_production(monkeypatch):
    monkeypatch.setenv("APP_ENVIRONMENT", "production")
    monkeypatch.setenv("APP_JWT_SECRET", "")
    with pytest.raises(ValidationError, match="APP_JWT_SECRET must be set"):
        Settings(_env_file=None)


def test_empty_redis_address_turns_redis_off(monkeypatch):
    monkeypatch.setenv("APP_REDIS_URL", "")
    assert Settings(_env_file=None).redis_url == ""
