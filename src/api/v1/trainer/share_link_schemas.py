from datetime import datetime
from typing import Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, EmailStr, model_validator

from src.api.v1.common.schemas import StrictRequest
from src.models.enums import ShareLinkKind


class CreateShareLink(StrictRequest):
    kind: ShareLinkKind
    target_email: EmailStr | None = None

    @model_validator(mode="after")
    def _check_target_email(self) -> Self:
        if self.kind is ShareLinkKind.COACH_UNIQUE and self.target_email is None:
            raise ValueError("target_email is required for coach_unique links")
        if self.kind is ShareLinkKind.PLAYER_STATIC and self.target_email is not None:
            raise ValueError("target_email is only valid for coach_unique links")
        return self


class ShareLinkResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    code: str
    kind: ShareLinkKind
    # Not EmailStr: GDPR erasure writes an `@invalid` placeholder, which EmailStr rejects.
    target_email: str | None
    expires_at: datetime | None
    max_uses: int | None
    use_count: int
    is_active: bool
    created_at: datetime
