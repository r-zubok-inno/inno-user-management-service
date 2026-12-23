from typing import Literal
from uuid import UUID

from pydantic import BaseModel, EmailStr, Field

from src.api.v1.common.schemas import Password, Role, StrictRequest, UserStatus
from src.models.identity import User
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
