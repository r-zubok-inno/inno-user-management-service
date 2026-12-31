from datetime import datetime
from uuid import UUID

from sqlalchemy import case, exists, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.enums import Role, UserStatus
from src.models.identity import Profile, User, UserEmailHistory


class UserRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def add(self, user: User, profile: Profile) -> None:
        """No ORM relationship links the two rows, so flush the FK parent first."""
        self._session.add(user)
        await self._session.flush()
        self._session.add(profile)

    def add_replaced_email(self, user_id: UUID, email: str, replaced_at: datetime) -> None:
        self._session.add(UserEmailHistory(user_id=user_id, email=email, replaced_at=replaced_at))

    async def get_by_id(self, user_id: UUID) -> User | None:
        return await self._session.get(User, user_id)

    async def get_status(self, user_id: UUID) -> UserStatus | None:
        result = await self._session.execute(select(User.status).where(User.id == user_id))
        return result.scalar_one_or_none()

    async def get_for_update(self, user_id: UUID) -> User | None:
        result = await self._session.execute(
            select(User)
            .where(User.id == user_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        return result.scalar_one_or_none()

    async def find_by_email(self, email: str) -> User | None:
        result = await self._session.execute(select(User).where(User.email == email))
        return result.scalar_one_or_none()

    async def has_email(self, user_id: UUID, email: str) -> bool:
        """`users.email` is CITEXT: the same identity rule as its uniqueness."""
        result = await self._session.execute(
            select(exists().where(User.id == user_id, User.email == email))
        )
        return bool(result.scalar_one())

    async def find_by_login(self, identifier: str) -> User | None:
        """Email or username (D-07). An email match wins if both exist."""
        result = await self._session.execute(
            select(User)
            .where(or_(User.email == identifier, User.username == identifier))
            .order_by(case((User.email == identifier, 0), else_=1))
            .limit(1)
        )
        return result.scalar_one_or_none()

    async def get_profile(self, user_id: UUID) -> Profile | None:
        return await self._session.get(Profile, user_id)

    async def get_profile_for_update(self, user_id: UUID) -> Profile | None:
        """Re-reads even if the row is already in the identity map."""
        return await self._session.get(
            Profile, user_id, populate_existing=True, with_for_update=True
        )

    async def lock_active_trainer_for_share(self, trainer_id: UUID) -> bool:
        """`SELECT ... FOR SHARE` on an active trainer row (TASK-002 R-02, race control step 2).

        Every path that creates tenant occupancy calls this first. The FK insert alone takes only
        FOR KEY SHARE, which an anonymising UPDATE does not conflict with. False means the trainer
        is gone or not active: the caller reports the target as not found.
        """
        result = await self._session.execute(
            select(User.id)
            .where(
                User.id == trainer_id,
                User.role == Role.TRAINER,
                User.status == UserStatus.ACTIVE,
            )
            .with_for_update(read=True)
        )
        return result.scalar_one_or_none() is not None
