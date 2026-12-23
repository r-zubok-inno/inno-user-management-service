from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.profiles import CoachProfile


class CoachRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_for_trainer(self, trainer_id: UUID, coach_id: UUID) -> CoachProfile | None:
        """Tenant-scoped on purpose: there is no bare get(id).

        Active rows only: after deactivation the coach's week is no longer this tenant's data.
        """
        result = await self._session.execute(
            select(CoachProfile).where(
                CoachProfile.id == coach_id,
                CoachProfile.trainer_id == trainer_id,
                CoachProfile.is_active.is_(True),
            )
        )
        return result.scalar_one_or_none()
