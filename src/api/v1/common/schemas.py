from datetime import datetime
from typing import Annotated
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import (
    AfterValidator,
    AnyHttpUrl,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
)

from src.core.errors import ErrorCode
from src.models.enums import Role, UserStatus

__all__ = [
    "ConfirmUploadRequest",
    "CursorPage",
    "ErrorDetail",
    "ErrorResponse",
    "HexColour",
    "NoNulStr",
    "Password",
    "Role",
    "StrictRequest",
    "Timezone",
    "UploadUrlResponse",
    "UserStatus",
    "Website",
    "known_timezone",
]

Password = Annotated[str, Field(min_length=12, max_length=128)]
Timezone = Annotated[str, Field(max_length=64, examples=["Europe/Minsk"])]
Website = Annotated[AnyHttpUrl, AfterValidator(lambda url: _fits_column(url))]  # http(s) only
HexColour = Annotated[str, StringConstraints(pattern=r"^#[0-9A-Fa-f]{6}$")]
# For query parameters; request bodies get the same rule from StrictRequest.
NoNulStr = Annotated[str, AfterValidator(lambda text: _reject_nul(text))]


class StrictRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    # "before": runs ahead of other validators and gives the error the field's own location.
    @field_validator("*", mode="before")
    @classmethod
    def _reject_nul_characters(cls, field_value: object) -> object:
        return _reject_nul(field_value) if isinstance(field_value, str) else field_value


class UploadUrlResponse(BaseModel):
    upload_url: str
    object_key: str
    required_headers: dict[str, str]
    expires_at: datetime


class ConfirmUploadRequest(StrictRequest):
    object_key: str = Field(min_length=1, max_length=255)


class CursorPage[T](BaseModel):
    items: list[T]
    next_cursor: str | None


class ErrorDetail(BaseModel):
    field: str | None = None
    message: str
    code: str | None = None


class ErrorResponse(BaseModel):
    status_code: int
    error: str
    error_code: ErrorCode
    message: str
    details: list[ErrorDetail] | dict[str, str | list[str]] | None = None
    request_id: str


def known_timezone(value: str) -> str:
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError("unknown IANA timezone") from exc
    return value


def _fits_column(url: AnyHttpUrl) -> AnyHttpUrl:
    if len(str(url)) > 255:
        raise ValueError("must be at most 255 characters")
    return url


def _reject_nul(text: str) -> str:
    # PostgreSQL text cannot store NUL; without this check the insert fails with a 500.
    if "\x00" in text:
        raise ValueError("must not contain NUL characters")
    return text
