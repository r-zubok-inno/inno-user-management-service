from datetime import datetime
from uuid import UUID

from pydantic import BaseModel

from src.repositories.coaches import CoachRow


class CoachSummary(BaseModel):
    id: UUID
    user_id: UUID
    display_name: str
    is_active: bool
    is_public: bool
    joined_at: datetime


def to_coach_summary(row: CoachRow) -> CoachSummary:
    return CoachSummary(
        id=row.coach.id,
        user_id=row.coach.user_id,
        display_name=row.display_name,
        is_active=row.coach.is_active,
        is_public=row.coach.is_public,
        joined_at=row.coach.joined_at,
    )
