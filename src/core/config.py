from datetime import timedelta
from functools import lru_cache
from typing import Self

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_MIN_SECRET_LENGTH = 32
_MIN_SALT_LENGTH = 16
_PRODUCTION_NAMES = frozenset({"prod", "production"})


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    environment: str = "local"
    database_url: str
    redis_url: str
    frontend_base_url: str = "http://localhost:3000"
    # Books priced seats in a local ledger that moves NO money. Refused in production.
    local_commerce_enabled: bool = False
    # Proxies whose X-Forwarded-For is trusted for the client IP (rate limits, ip_hash). Comma list
    # of IPs/CIDRs. Never "*" in production: any caller could then spoof its IP.
    forwarded_allow_ips: str = "127.0.0.1"

    jwt_signing_key: SecretStr
    jwt_kid: str = "k1"
    hash_salt: SecretStr
    # Encrypts the raw one-time token kept on one_time_tokens until the email is sent (decision A2).
    delivery_encryption_key: SecretStr

    access_ttl_seconds: int = 900
    refresh_ttl_days: int = 30
    refresh_grace_seconds: int = 5
    password_reset_ttl_minutes: int = 60
    email_verify_ttl_hours: int = 24
    email_change_ttl_hours: int = 24
    trainer_setup_ttl_hours: int = 24
    impersonation_ttl_minutes: int = 60
    # CONFIRM with the DPO (plan D-06): must be >= database backup retention. Bounds stop typos.
    erasure_retention_years: int = Field(default=7, ge=1, le=10)
    principal_cache_ttl_seconds: int = 30

    # Object storage. Without a bucket every storage call is refused.
    s3_bucket: str | None = None
    s3_region: str = "us-east-1"
    s3_endpoint_url: str | None = None
    s3_public_endpoint_url: str | None = None
    s3_public_base_url: str | None = None
    s3_access_key_id: SecretStr | None = None
    s3_secret_access_key: SecretStr | None = None

    argon2_time_cost: int = 3
    argon2_memory_cost_kib: int = 65536
    argon2_parallelism: int = 4
    hashing_concurrency: int = 4

    @field_validator("jwt_signing_key", "delivery_encryption_key")
    @classmethod
    def _check_secret_length(cls, secret: SecretStr) -> SecretStr:
        if len(secret.get_secret_value()) < _MIN_SECRET_LENGTH:
            raise ValueError(f"must be at least {_MIN_SECRET_LENGTH} characters")
        return secret

    @field_validator("hash_salt")
    @classmethod
    def _check_salt(cls, secret: SecretStr) -> SecretStr:
        if len(secret.get_secret_value()) < _MIN_SALT_LENGTH:
            raise ValueError(f"must be at least {_MIN_SALT_LENGTH} characters")
        return secret

    @model_validator(mode="after")
    def _check_s3(self) -> Self:
        if self.s3_bucket and not self.s3_public_base_url:
            raise ValueError("s3_public_base_url is required when s3_bucket is set")
        return self

    @model_validator(mode="after")
    def _check_local_commerce(self) -> Self:
        is_production = self.environment.strip().lower() in _PRODUCTION_NAMES
        if self.local_commerce_enabled and is_production:
            raise ValueError("local_commerce_enabled is not allowed in production")
        return self

    @property
    def impersonation_ttl(self) -> timedelta:
        return timedelta(minutes=self.impersonation_ttl_minutes)

    @property
    def access_ttl(self) -> timedelta:
        return timedelta(seconds=self.access_ttl_seconds)

    @property
    def refresh_ttl(self) -> timedelta:
        return timedelta(days=self.refresh_ttl_days)

    @property
    def docs_enabled(self) -> bool:
        return self.environment != "production"


@lru_cache
def get_settings() -> Settings:
    return Settings()
