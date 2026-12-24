from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from src.api.v1.common.schemas import StrictRequest
from src.models.enums import ApprovalStatus


class ApprovalResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    player_profile_id: UUID
    trainer_id: UUID
    subject_type: str
    subject_id: UUID
    amount_cents: int | None
    currency: Literal["USD"] | None
    token_amount: int | None
    status: ApprovalStatus
    requested_at: datetime
    expires_at: datetime
    responded_at: datetime | None
    parent_note: str | None


class DenyApprovalRequest(StrictRequest):
    parent_note: str | None = Field(default=None, max_length=500)
