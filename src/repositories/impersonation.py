from datetime import datetime
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.enums import Role, UserStatus
from src.models.identity import ImpersonationSession, User


class ImpersonationRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    def add(self, row: ImpersonationSession) -> None:
        self._session.add(row)

    async def get_open(
        self, *, family_id: UUID, admin_user_id: UUID, target_user_id: UUID, now: datetime
    ) -> ImpersonationSession | None:
        """Open, unexpired, bound to this admin and target; the admin must still be an active admin."""
        result = await self._session.execute(
            select(ImpersonationSession)
            .join(User, User.id == ImpersonationSession.admin_user_id)
            .where(
                ImpersonationSession.family_id == family_id,
                ImpersonationSession.admin_user_id == admin_user_id,
                ImpersonationSession.target_user_id == target_user_id,
                ImpersonationSession.ended_at.is_(None),
                ImpersonationSession.expires_at > now,
                User.status == UserStatus.ACTIVE,
                User.role == Role.SUPER_ADMIN,
            )
        )
        return result.scalar_one_or_none()

    async def get_by_family_for_update(self, family_id: UUID) -> ImpersonationSession | None:
        result = await self._session.execute(
            select(ImpersonationSession)
            .where(ImpersonationSession.family_id == family_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        return result.scalar_one_or_none()

    async def close_for_targets(
        self, target_user_ids: list[UUID], now: datetime, end_reason: str
    ) -> None:
        await self._session.execute(
            update(ImpersonationSession)
            .where(
                ImpersonationSession.target_user_id.in_(target_user_ids),
                ImpersonationSession.ended_at.is_(None),
            )
            .values(ended_at=now, end_reason=end_reason)
            .execution_options(synchronize_session=False)
        )

    async def expire_due(self, now: datetime, limit: int) -> list[tuple[UUID, UUID, UUID, UUID]]:
        """Close up to `limit` due sessions. Returns (id, family_id, admin_id, target_id).

        SKIP LOCKED keeps the sweeper from waiting on a session an exit request holds.
        """
        due = (
            select(ImpersonationSession.id)
            .where(ImpersonationSession.ended_at.is_(None), ImpersonationSession.expires_at <= now)
            .order_by(ImpersonationSession.expires_at)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        result = await self._session.execute(
            update(ImpersonationSession)
            .where(ImpersonationSession.id.in_(due))
            .values(ended_at=now, end_reason="expired")
            .returning(
                ImpersonationSession.id,
                ImpersonationSession.family_id,
                ImpersonationSession.admin_user_id,
                ImpersonationSession.target_user_id,
            )
            .execution_options(synchronize_session=False)
        )
        return [(row[0], row[1], row[2], row[3]) for row in result.all()]
