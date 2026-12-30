from datetime import timedelta
from typing import Any, cast

from pydantic import SecretStr, ValidationError
from pytest import mark, raises
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.config import Settings
from src.integrations.local_commerce import (
    LocalPurchaseGateway,
    LocalRsvpGateway,
    build_commerce_gateways,
)
from src.integrations.s3_storage import S3ObjectStorage, build_object_storage
from src.integrations.stub_gateways import (
    NoCommitmentsRsvpGateway,
    UnavailablePurchaseGateway,
    UnconfiguredObjectStorage,
)
from tests.conftest import START
from tests.fakes.clock import FrozenClock
from tests.fakes.session import borrow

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


def test__settings__admin_defaults() -> None:
    settings = _build(_VALID)

    assert settings.impersonation_ttl == timedelta(minutes=60)
    assert settings.erasure_retention_years == 7


@mark.parametrize("years", [0, 11, -1])
def test__settings__erasure_retention_years_outside_1_to_10_is_rejected(years: int) -> None:
    with raises(ValidationError):
        Settings(_env_file=None, **cast("dict[str, Any]", _VALID), erasure_retention_years=years)


def _build(values: dict[str, str]) -> Settings:
    return Settings(_env_file=None, **cast("dict[str, Any]", values))


def test__settings__bucket_requires_a_public_base_url() -> None:
    with raises(ValidationError):
        _build(_VALID | {"s3_bucket": "identity"})


def test__object_storage__is_refusing_without_a_bucket() -> None:
    storage = build_object_storage(_build(_VALID), FrozenClock(START))

    assert isinstance(storage, UnconfiguredObjectStorage)


def test__object_storage__is_s3_with_a_bucket() -> None:
    settings = _build(
        _VALID | {"s3_bucket": "identity", "s3_public_base_url": "https://cdn.example.com"}
    )

    storage = build_object_storage(settings, FrozenClock(START))

    assert isinstance(storage, S3ObjectStorage)
    assert storage.url_for("logos/a.png") == "https://cdn.example.com/logos/a.png"


def test__settings__local_commerce_is_off_by_default() -> None:
    assert _build(_VALID).local_commerce_enabled is False


@mark.parametrize("environment", ["production", "Production", "prod"])
def test__settings__local_commerce_is_refused_in_production(environment: str) -> None:
    with raises(ValidationError):
        _build({**_VALID, "environment": environment, "local_commerce_enabled": "true"})


@mark.parametrize(
    ("enabled", "rsvp_type", "purchases_type"),
    [
        ("true", LocalRsvpGateway, LocalPurchaseGateway),
        ("false", NoCommitmentsRsvpGateway, UnavailablePurchaseGateway),
    ],
)
def test__commerce_gateways__follow_the_opt_in(
    enabled: str, rsvp_type: type, purchases_type: type
) -> None:
    settings = _build(_VALID | {"local_commerce_enabled": enabled})

    rsvp, purchases = build_commerce_gateways(settings, borrow(AsyncSession()), FrozenClock(START))

    assert (type(rsvp), type(purchases)) == (rsvp_type, purchases_type)
