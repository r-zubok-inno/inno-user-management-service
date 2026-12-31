from datetime import datetime
from typing import Literal, Self
from uuid import UUID

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

from src.api.v1.common.schemas import StrictRequest, Timezone, known_timezone


class CreateEvent(StrictRequest):
    title: str = Field(min_length=1, max_length=120)
    starts_at: AwareDatetime
    ends_at: AwareDatetime
    timezone: Timezone
    price_cents: int | None = Field(default=None, gt=0, le=10_000_000)
    token_price: int | None = Field(default=None, gt=0, le=1_000_000)

    @field_validator("timezone")
    @classmethod
    def _known_timezone(cls, zone: str) -> str:
        return known_timezone(zone)

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if self.ends_at <= self.starts_at:
            raise ValueError("ends_at must be after starts_at")
        if (self.price_cents is None) == (self.token_price is None):
            raise ValueError("exactly one of price_cents and token_price is required")
        return self


class EventResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    trainer_id: UUID
    title: str
    starts_at: datetime
    ends_at: datetime
    timezone: str
    price_cents: int | None
    token_price: int | None


class RsvpPending(BaseModel):
    approval_id: UUID
    status: Literal["pending"]
    expires_at: datetime


class RsvpConfirmed(BaseModel):
    event_id: UUID
    player_profile_id: UUID
    status: Literal["confirmed"]
