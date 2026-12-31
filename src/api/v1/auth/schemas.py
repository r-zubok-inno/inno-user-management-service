from typing import Literal
from uuid import UUID

from pydantic import BaseModel, EmailStr, Field, field_validator

from src.api.v1.common.schemas import (
    Password,
    Role,
    StrictRequest,
    Timezone,
    UserStatus,
    known_timezone,
)
from src.core.errors import DomainError, ErrorCode, ErrorDetailData
from src.models.identity import User
from src.services.registration import NewAccount, Redemption
from src.services.sessions import IssuedTokens

_TOKEN = Field(min_length=20, max_length=200)


class LoginRequest(StrictRequest):
    identifier: str = Field(
        min_length=1, max_length=255, description="Email, or username for child logins (D-07)"
    )
    password: str = Field(min_length=1, max_length=128)


class RefreshRequest(StrictRequest):
    refresh_token: str = _TOKEN


class LogoutRequest(StrictRequest):
    refresh_token: str = _TOKEN


class PasswordResetRequest(StrictRequest):
    email: EmailStr


class PasswordResetConfirm(StrictRequest):
    token: str = _TOKEN
    new_password: Password


class VerifyEmailRequest(StrictRequest):
    token: str = _TOKEN


class EmailChangeConfirm(StrictRequest):
    token: str = _TOKEN


class SetupRequest(StrictRequest):
    token: str = _TOKEN
    new_password: Password


class SwitchContextRequest(StrictRequest):
    trainer_id: UUID
    refresh_token: str = _TOKEN


class AcceptedResponse(BaseModel):
    status: Literal["accepted"] = "accepted"


class TokenPair(BaseModel):
    access_token: str
    refresh_token: str
    token_type: Literal["bearer"] = "bearer"  # noqa: S105
    expires_in: int = Field(examples=[900], description="Access token TTL in seconds")
    trainer_id: UUID | None = Field(
        description="Tenant bound to the access token; null for super_admin"
    )


class UserBrief(BaseModel):
    id: UUID
    email: str  # str, not EmailStr: child logins hold child+<uuid>@users.invalid
    role: Role
    status: UserStatus
    email_verified: bool
    must_change_password: bool


class AuthResponse(TokenPair):
    user: UserBrief


def to_token_pair(tokens: IssuedTokens) -> TokenPair:
    return TokenPair(
        access_token=tokens.access_token,
        refresh_token=tokens.refresh_token,
        expires_in=tokens.expires_in,
        trainer_id=tokens.trainer_id,
    )


def to_user_brief(user: User) -> UserBrief:
    return UserBrief(
        id=user.id,
        email=user.email,
        role=user.role,
        status=user.status,
        email_verified=user.is_email_verified,
        must_change_password=user.must_change_password,
    )


def to_auth_response(user: User, tokens: IssuedTokens) -> AuthResponse:
    return AuthResponse(**to_token_pair(tokens).model_dump(), user=to_user_brief(user))


_REQUIRED_FOR_NEW_ACCOUNT = ("email", "password", "first_name", "last_name", "timezone")


class RegisterRequest(StrictRequest):
    """One model for both callers; which fields are required depends on authentication."""

    email: EmailStr | None = None
    password: Password | None = None
    first_name: str | None = Field(default=None, min_length=1, max_length=100)
    last_name: str | None = Field(default=None, min_length=1, max_length=100)
    phone: str | None = Field(default=None, max_length=32)
    timezone: Timezone | None = None
    player_profile_ids: list[UUID] | None = Field(default=None, min_length=1, max_length=20)

    @field_validator("timezone")
    @classmethod
    def _check_timezone(cls, zone: str | None) -> str | None:
        return None if zone is None else known_timezone(zone)


class RegistrationResult(BaseModel):
    trainer_id: UUID
    linked_player_profile_ids: list[UUID]
    already_linked: bool


def to_new_account(body: RegisterRequest | None) -> NewAccount:
    request = body or RegisterRequest()
    if (
        request.email is None
        or request.password is None
        or request.first_name is None
        or request.last_name is None
        or request.timezone is None
    ):
        missing = [
            ErrorDetailData(name, "Field required", "missing")
            for name in _REQUIRED_FOR_NEW_ACCOUNT
            if getattr(request, name) is None
        ]
        raise DomainError(ErrorCode.VALIDATION_ERROR, "Request validation failed.", details=missing)
    return NewAccount(
        email=str(request.email),
        password=request.password,
        first_name=request.first_name,
        last_name=request.last_name,
        phone=request.phone,
        timezone=request.timezone,
        player_profile_ids=tuple(request.player_profile_ids or ()),
    )


def redeemable_profile_ids(body: RegisterRequest | None) -> list[UUID]:
    """A signed-in caller sends no account fields: ignoring a password silently would mislead."""
    if body is None:
        return []
    if body.model_fields_set - {"player_profile_ids"}:
        raise DomainError(
            ErrorCode.VALIDATION_ERROR, "Only player_profile_ids is allowed when signed in."
        )
    return body.player_profile_ids or []


def to_registration_result(redemption: Redemption) -> RegistrationResult:
    return RegistrationResult(
        trainer_id=redemption.trainer_id,
        linked_player_profile_ids=redemption.linked_player_profile_ids,
        already_linked=redemption.already_linked,
    )
