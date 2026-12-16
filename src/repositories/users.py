from uuid import UUID

from sqlalchemy import case, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.identity import Profile, User


class UserRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def add(self, user: User, profile: Profile) -> None:
        """No ORM relationship links the two rows, so flush the FK parent first."""
        self._session.add(user)
        await self._session.flush()
        self._session.add(profile)

    async def get_by_id(self, user_id: UUID) -> User | None:
        return await self._session.get(User, user_id)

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
