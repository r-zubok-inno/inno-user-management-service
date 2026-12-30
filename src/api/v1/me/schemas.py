from datetime import datetime
from enum import StrEnum
from uuid import UUID

from pydantic import BaseModel, EmailStr, Field, ValidationInfo, field_validator

from src.api.v1.auth.schemas import UserBrief
from src.api.v1.common.schemas import Password, StrictRequest, Timezone, known_timezone
from src.services.avatars import MAX_AVATAR_BYTES

_NOT_NULLABLE = ("first_name", "last_name", "timezone")


class ProfileResponse(BaseModel):
    first_name: str
    last_name: str
    phone: str | None
    school: str | None
    timezone: Timezone
    avatar_url: str | None


class MeResponse(BaseModel):
    user: UserBrief
    profile: ProfileResponse
    trainer_id: UUID | None
    impersonated_by: UUID | None


class UpdateMe(StrictRequest):
    first_name: str | None = Field(default=None, min_length=1, max_length=100)
    last_name: str | None = Field(default=None, min_length=1, max_length=100)
    phone: str | None = Field(default=None, max_length=32)
    school: str | None = Field(default=None, max_length=255)
    timezone: Timezone | None = None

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


class ChangePasswordRequest(StrictRequest):
    current_password: str = Field(min_length=1, max_length=128)
    new_password: Password


class EmailChangeRequest(StrictRequest):
    new_email: EmailStr
    current_password: str = Field(min_length=1, max_length=128)


class AvatarContentType(StrEnum):
    JPEG = "image/jpeg"
    PNG = "image/png"
    WEBP = "image/webp"


class UploadUrlRequest(StrictRequest):
    content_type: AvatarContentType
    size_bytes: int = Field(gt=0, le=MAX_AVATAR_BYTES)


class AvatarUploadResponse(BaseModel):
    upload_url: str
    avatar_key: str
    required_headers: dict[str, str]
    expires_at: datetime


class ConfirmAvatarRequest(StrictRequest):
    avatar_key: str = Field(min_length=1, max_length=255)


class ContextItem(BaseModel):
    trainer_id: UUID
    business_name: str
    slug: str
    logo_url: str | None
    is_current: bool
    linked_player_profile_ids: list[UUID]


class ContextsResponse(BaseModel):
    items: list[ContextItem]
