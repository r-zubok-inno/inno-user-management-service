from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import Select, exists, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from src.core.pagination import PageRequest
from src.models.enums import UserStatus
from src.models.identity import Profile, User
from src.models.profiles import CoachProfile, TrainerProfile
from src.repositories.keyset import keyset_after


@dataclass(frozen=True)
class CoachRow:
    coach: CoachProfile
    first_name: str
    last_name: str

    @property
    def display_name(self) -> str:
        return f"{self.first_name} {self.last_name}"


@dataclass(frozen=True)
class PublicCoachRow(CoachRow):
    trainer_business_name: str


class CoachRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    def add(self, coach: CoachProfile) -> None:
        self._session.add(coach)

    async def business_name_of(self, trainer_id: UUID) -> str | None:
        result = await self._session.execute(
            select(TrainerProfile.business_name).where(TrainerProfile.user_id == trainer_id)
        )
        return result.scalar_one_or_none()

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

    async def get_active_by_user(
        self, user_id: UUID, *, for_update: bool = False
    ) -> CoachProfile | None:
        query = select(CoachProfile).where(
            CoachProfile.user_id == user_id, CoachProfile.is_active.is_(True)
        )
        if for_update:
            query = query.with_for_update().execution_options(populate_existing=True)
        return (await self._session.execute(query)).scalar_one_or_none()

    async def lock_for_trainer(self, trainer_id: UUID, coach_id: UUID) -> CoachRow | None:
        """`FOR UPDATE` on the coach row only. Inactive rows are included."""
        result = await self._session.execute(
            _roster(trainer_id)
            .where(CoachProfile.id == coach_id)
            .with_for_update(of=CoachProfile)
            .execution_options(populate_existing=True)
        )
        found = result.one_or_none()
        return CoachRow(*found) if found else None

    async def list_for_trainer(
        self, trainer_id: UUID, page: PageRequest, *, is_active: bool | None = None
    ) -> list[CoachRow]:
        query = _roster(trainer_id).where(
            keyset_after(CoachProfile.created_at, CoachProfile.id, page.after)
        )
        if is_active is not None:
            query = query.where(CoachProfile.is_active.is_(is_active))
        result = await self._session.execute(
            query.order_by(CoachProfile.created_at, CoachProfile.id).limit(page.fetch_size)
        )
        return [CoachRow(*found) for found in result]

    async def find_public(self, coach_id: UUID) -> PublicCoachRow | None:
        """Cross-tenant on purpose (FR-043): only what the coach chose to publish.

        A suspended or erased coach, or one under such a trainer, is not published.
        """
        coach_user, trainer_user = aliased(User), aliased(User)
        result = await self._session.execute(
            select(
                CoachProfile, Profile.first_name, Profile.last_name, TrainerProfile.business_name
            )
            .join(Profile, Profile.user_id == CoachProfile.user_id)
            .join(TrainerProfile, TrainerProfile.user_id == CoachProfile.trainer_id)
            .join(coach_user, coach_user.id == CoachProfile.user_id)
            .join(trainer_user, trainer_user.id == CoachProfile.trainer_id)
            .where(
                CoachProfile.id == coach_id,
                CoachProfile.is_active.is_(True),
                CoachProfile.is_public.is_(True),
                coach_user.status == UserStatus.ACTIVE,
                trainer_user.status == UserStatus.ACTIVE,
            )
        )
        found = result.one_or_none()
        return PublicCoachRow(*found) if found else None

    async def is_active_coach_email(self, email: str) -> bool:
        """Cross-tenant on purpose (FR-040): a coach is active under one trainer at a time.

        `users.email` is CITEXT, so the comparison ignores case.
        """
        result = await self._session.execute(
            select(
                exists().where(
                    CoachProfile.user_id == User.id,
                    CoachProfile.is_active.is_(True),
                    User.email == email,
                )
            )
        )
        return result.scalar_one()


def _roster(trainer_id: UUID) -> Select[CoachProfile, str, str]:
    return (
        select(CoachProfile, Profile.first_name, Profile.last_name)
        .join(Profile, Profile.user_id == CoachProfile.user_id)
        .where(CoachProfile.trainer_id == trainer_id)
    )
