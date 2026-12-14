from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from src.core.errors import ErrorCode
from src.models.enums import Role, UserStatus

__all__ = [
    "CursorPage",
    "ErrorDetail",
    "ErrorResponse",
    "HexColour",
    "Password",
    "Role",
    "StrictRequest",
    "Timezone",
    "UserStatus",
]

Password = Annotated[str, Field(min_length=12, max_length=128)]
Timezone = Annotated[str, Field(max_length=64, examples=["Europe/Minsk"])]
HexColour = Annotated[str, StringConstraints(pattern=r"^#[0-9A-Fa-f]{6}$")]


class StrictRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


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
    details: list[ErrorDetail] | dict[str, str] | None = None
    request_id: str
