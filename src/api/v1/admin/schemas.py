from datetime import date, datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, EmailStr, Field, ValidationInfo, field_validator

from src.api.v1.auth.schemas import TokenPair, to_token_pair
from src.api.v1.common.schemas import (
    Role,
    StrictRequest,
    Timezone,
    UserStatus,
    Website,
    known_timezone,
)
from src.models.identity import Profile, User
from src.services.admin import AdminUserView
from src.services.impersonation import ImpersonationStarted


class ImpersonateRequest(StrictRequest):
    reason: str = Field(min_length=5, max_length=500)


class ImpersonationResponse(TokenPair):
    session_id: UUID
    expires_at: datetime
    target_user_id: UUID


def to_impersonation_response(started: ImpersonationStarted) -> ImpersonationResponse:
    pair = to_token_pair(started.tokens)
    return ImpersonationResponse(
        **pair.model_dump(),
        session_id=started.session_id,
        expires_at=started.expires_at,
        target_user_id=started.target_user_id,
    )


_NOT_NULLABLE = ("first_name", "last_name", "timezone", "email_verified")


class AdminUserSummary(BaseModel):
    id: UUID
    email: str  # str, not EmailStr: erased rows hold erase+<uuid>@invalid (plan D-09)
    role: Role
    status: UserStatus
    first_name: str
    last_name: str
    created_at: datetime
    last_login_at: datetime | None


class TrainerProfileBrief(BaseModel):
    business_name: str
    slug: str
    address: str | None
    website: str | None
    description: str | None


class CoachProfileBrief(BaseModel):
    trainer_id: UUID
    is_active: bool


class AdminUserDetail(AdminUserSummary):
    phone: str | None
    timezone: Timezone
    email_verified: bool
    must_change_password: bool
    deleted_at: datetime | None
    trainer_profile: TrainerProfileBrief | None
    coach_profile: CoachProfileBrief | None


class AdminUpdateUser(StrictRequest):
    first_name: str | None = Field(default=None, min_length=1, max_length=100)
    last_name: str | None = Field(default=None, min_length=1, max_length=100)
    phone: str | None = Field(default=None, max_length=32)
    timezone: Timezone | None = None
    email_verified: bool | None = None

    @field_validator(*_NOT_NULLABLE, mode="before")
    @classmethod
    def _required_fields_cannot_be_null(cls, value: object, info: ValidationInfo) -> object:
        if value is None:
            raise ValueError(f"{info.field_name} cannot be null")
        return value

    @field_validator("timezone")
    @classmethod
    def _known_timezone(cls, value: str) -> str:
        return known_timezone(value)


def to_summary(user: User, profile: Profile) -> AdminUserSummary:
    return AdminUserSummary(
        id=user.id,
        email=user.email,
        role=user.role,
        status=user.status,
        first_name=profile.first_name,
        last_name=profile.last_name,
        created_at=user.created_at,
        last_login_at=user.last_login_at,
    )


def to_detail(view: AdminUserView) -> AdminUserDetail:
    user, profile = view.user, view.profile
    return AdminUserDetail(
        **to_summary(user, profile).model_dump(),
        phone=profile.phone,
        timezone=profile.timezone,
        email_verified=user.is_email_verified,
        must_change_password=user.must_change_password,
        deleted_at=user.deleted_at,
        trainer_profile=(
            TrainerProfileBrief(
                business_name=view.trainer.business_name,
                slug=view.trainer.slug,
                address=view.trainer.address,
                website=view.trainer.website,
                description=view.trainer.description,
            )
            if view.trainer
            else None
        ),
        coach_profile=(
            CoachProfileBrief(trainer_id=view.coach.trainer_id, is_active=view.coach.is_active)
            if view.coach
            else None
        ),
    )


class ProvisionTrainer(StrictRequest):
    email: EmailStr
    first_name: str = Field(min_length=1, max_length=100)
    last_name: str = Field(min_length=1, max_length=100)
    business_name: str = Field(min_length=1, max_length=150)
    slug: str = Field(min_length=3, max_length=60, pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
    phone: str | None = Field(default=None, max_length=32)
    address: str | None = Field(default=None, max_length=255)
    website: Website | None = None
    description: str | None = Field(default=None, max_length=2000)
    timezone: Timezone = "UTC"

    @field_validator("timezone")
    @classmethod
    def _known_timezone(cls, value: str) -> str:
        return known_timezone(value)


class ProvisionTrainerResponse(BaseModel):
    id: UUID
    email: str
    business_name: str
    slug: str
    status: Literal["pending"] = "pending"


class StatusChangeRequest(StrictRequest):
    reason: str | None = Field(default=None, max_length=500)


class EraseRequest(StrictRequest):
    reason: str | None = Field(default=None, max_length=500)


class ErasureResponse(BaseModel):
    user_id: UUID
    erased_at: datetime
    legal_retention_until: date
    erased_dependent_count: int
