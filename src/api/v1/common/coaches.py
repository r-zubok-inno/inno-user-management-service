"""Shared by the coach's own profile and the public view."""

from pydantic import Field

from src.api.v1.common.schemas import StrictRequest


class Certification(StrictRequest):
    name: str = Field(min_length=1, max_length=120)
    issuer: str | None = Field(default=None, max_length=120)
    year: int | None = Field(default=None, ge=1950, le=2100)
