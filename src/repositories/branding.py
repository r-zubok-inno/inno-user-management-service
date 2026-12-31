from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.enums import UserStatus
from src.models.identity import User
from src.models.profiles import TrainerProfile


class BrandingRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get(self, trainer_id: UUID) -> TrainerProfile | None:
        return await self._session.get(TrainerProfile, trainer_id)

    async def get_for_update(self, trainer_id: UUID) -> TrainerProfile | None:
        """Re-reads even if the row is already in the identity map."""
        return await self._session.get(
            TrainerProfile, trainer_id, populate_existing=True, with_for_update=True
        )

    async def active_by_slug(self, slug: str) -> TrainerProfile | None:
        result = await self._session.execute(
            select(TrainerProfile)
            .join(User, User.id == TrainerProfile.user_id)
            .where(TrainerProfile.slug == slug, User.status == UserStatus.ACTIVE)
        )
        return result.scalar_one_or_none()
