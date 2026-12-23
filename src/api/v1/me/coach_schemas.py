from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator

from src.api.v1.common.coaches import Certification
from src.api.v1.common.schemas import StrictRequest


class CoachProfileResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    trainer_id: UUID
    bio: str | None
    credentials: str | None
    certifications: list[Certification]
    is_public: bool
    is_active: bool
    joined_at: datetime


class UpdateCoachProfile(StrictRequest):
    bio: str | None = Field(default=None, max_length=2000)
    credentials: str | None = Field(default=None, max_length=1000)
    certifications: list[Certification] | None = Field(default=None, max_length=30)
    is_public: bool | None = None

    @field_validator("certifications", "is_public", mode="before")
    @classmethod
    def _cannot_be_null(cls, field_value: object, info: ValidationInfo) -> object:
        if field_value is None:
            raise ValueError(f"{info.field_name} cannot be null")
        return field_value
