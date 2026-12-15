from typing import Self
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, Field, field_validator, model_validator

from src.api.v1.auth.schemas import UserBrief
from src.api.v1.common.schemas import Password, StrictRequest, Timezone

_NOT_NULLABLE = ("first_name", "last_name", "timezone")


class ProfileResponse(BaseModel):
    first_name: str
    last_name: str
    phone: str | None
    school: str | None
    timezone: Timezone
    avatar_url: (
        str | None
    )  # P1 always null; presigned URL derivation arrives with the avatar flow in P2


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

    @field_validator("timezone")
    @classmethod
    def _known_timezone(cls, value: str | None) -> str | None:
        if value is None:
            return None
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError("unknown IANA timezone") from exc
        return value

    @model_validator(mode="after")
    def _required_fields_cannot_be_null(self) -> Self:
        for name in _NOT_NULLABLE:
            if name in self.model_fields_set and getattr(self, name) is None:
                raise ValueError(f"{name} cannot be null")
        return self


class ChangePasswordRequest(StrictRequest):
    current_password: str = Field(min_length=1, max_length=128)
    new_password: Password


class ContextItem(BaseModel):
    trainer_id: UUID
    business_name: str
    slug: str
    logo_url: str | None
    is_current: bool
    linked_player_profile_ids: list[UUID]


class ContextsResponse(BaseModel):
    items: list[ContextItem]
