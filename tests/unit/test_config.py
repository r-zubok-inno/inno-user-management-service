from typing import Any, cast

from pydantic import SecretStr, ValidationError
from pytest import raises

from src.core.config import Settings

_VALID: dict[str, str] = {
    "database_url": "postgresql+asyncpg://user:pw@localhost/db",
    "redis_url": "redis://localhost:6379/0",
    "jwt_signing_key": "k" * 32,
    "hash_salt": "s" * 16,
    "delivery_encryption_key": "d" * 32,
}


def test__settings__loads_defaults() -> None:
    settings = _build(_VALID)

    assert settings.access_ttl_seconds == 900
    assert settings.refresh_ttl_days == 30
    assert settings.refresh_grace_seconds == 5
    assert settings.principal_cache_ttl_seconds == 30
    assert settings.environment == "local"
    assert isinstance(settings.jwt_signing_key, SecretStr)


def test__settings__rejects_short_signing_key() -> None:
    with raises(ValidationError):
        _build({**_VALID, "jwt_signing_key": "short"})


def test__settings__rejects_short_delivery_key() -> None:
    with raises(ValidationError):
        _build({**_VALID, "delivery_encryption_key": "short"})


def test__settings__requires_database_url() -> None:
    values = {key: value for key, value in _VALID.items() if key != "database_url"}
    with raises(ValidationError):
        _build(values)


def test__settings__docs_disabled_in_production() -> None:
    assert _build({**_VALID, "environment": "production"}).docs_enabled is False


def _build(values: dict[str, str]) -> Settings:
    return Settings(_env_file=None, **cast("dict[str, Any]", values))
