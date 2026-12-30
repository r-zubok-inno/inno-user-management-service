from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from src.api.v1.common.schemas import StrictRequest


class AddPaymentMethod(StrictRequest):
    # The pattern cannot match a card number: raw PAN must never reach this service.
    provider_token: str = Field(pattern=r"^pm_[A-Za-z0-9]{8,64}$")


class PaymentMethodResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    created_at: datetime
