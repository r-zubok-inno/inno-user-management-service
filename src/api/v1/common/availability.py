from datetime import time
from typing import Self
from uuid import UUID

from pydantic import BaseModel, Field, field_validator, model_validator

from src.api.v1.common.schemas import StrictRequest, Timezone
from src.core.availability import Window
from src.services.availability import Week


class AvailabilityWindowIn(StrictRequest):
    weekday: int = Field(ge=0, le=6, description="0 = Monday")
    start_time: time
    end_time: time
    is_available: bool = True

    @field_validator("start_time", "end_time")
    @classmethod
    def _local_wall_clock(cls, field_value: time) -> time:
        # The column has no offset, and aware and naive times cannot be compared.
        if field_value.tzinfo is not None:
            raise ValueError("must be a local time without a UTC offset")
        return field_value

    @model_validator(mode="after")
    def _ordered(self) -> Self:
        if self.start_time >= self.end_time:
            raise ValueError("start_time must be before end_time")
        return self


class ReplaceAvailabilityRequest(StrictRequest):
    windows: list[AvailabilityWindowIn] = Field(max_length=70)

    def to_windows(self) -> list[Window]:
        return [
            Window(item.weekday, item.start_time, item.end_time, item.is_available)
            for item in self.windows
        ]


class AvailabilityWindowOut(BaseModel):
    id: UUID
    weekday: int
    start_time: time
    end_time: time
    is_available: bool


class AvailabilityResponse(BaseModel):
    timezone: Timezone
    windows: list[AvailabilityWindowOut]


def to_availability_response(week: Week) -> AvailabilityResponse:
    return AvailabilityResponse(
        timezone=week.timezone,
        windows=[
            AvailabilityWindowOut(
                id=row.id,
                weekday=row.weekday,
                start_time=row.start_time,
                end_time=row.end_time,
                is_available=row.is_available,
            )
            for row in week.windows
        ],
    )
