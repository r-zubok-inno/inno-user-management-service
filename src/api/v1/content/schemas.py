from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict


class ContentResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    trainer_id: UUID
    title: str
    body: str
    created_at: datetime
