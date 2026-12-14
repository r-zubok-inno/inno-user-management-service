from collections.abc import Sequence
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from src.models.enums import LinkStatus, UserStatus
from src.models.identity import User
from src.models.profiles import CoachProfile, PlayerProfile, TrainerPlayerLink, TrainerProfile


@dataclass(frozen=True)
class TrainerContextRow:
    trainer_id: UUID
    business_name: str
    slug: str
    logo_key: str | None


class TenancyRepository:
    """Read side of tenant validity. A trainer must be ACTIVE for any context under it."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def player_trainer_ids(self, user_id: UUID) -> list[UUID]:
        """Trainers with an active link on the user's own profile, most recently linked first."""
        result = await self._session.execute(
            select(TrainerPlayerLink.trainer_id)
            .join(PlayerProfile, PlayerProfile.id == TrainerPlayerLink.player_profile_id)
            .join(User, User.id == TrainerPlayerLink.trainer_id)
            .where(
                TrainerPlayerLink.status == LinkStatus.ACTIVE,
                PlayerProfile.is_active.is_(True),
                User.status == UserStatus.ACTIVE,
                _own_profile_clause(user_id),
            )
            .group_by(TrainerPlayerLink.trainer_id)
            .order_by(func.max(TrainerPlayerLink.linked_at).desc())
        )
        return list(result.scalars())

    async def coach_trainer_id(self, user_id: UUID) -> UUID | None:
        result = await self._session.execute(
            select(CoachProfile.trainer_id)
            .join(User, User.id == CoachProfile.trainer_id)
            .where(
                CoachProfile.user_id == user_id,
                CoachProfile.is_active.is_(True),
                User.status == UserStatus.ACTIVE,
            )
        )
        return result.scalar_one_or_none()

    async def trainer_rows(self, trainer_ids: Sequence[UUID]) -> dict[UUID, TrainerContextRow]:
        result = await self._session.execute(
            select(TrainerProfile).where(TrainerProfile.user_id.in_(trainer_ids))
        )
        return {
            row.user_id: TrainerContextRow(row.user_id, row.business_name, row.slug, row.logo_key)
            for row in result.scalars()
        }

    async def linked_profile_ids_by_trainer(self, user_id: UUID) -> dict[UUID, list[UUID]]:
        """Every active profile the user owns or logs in as, grouped by trainer."""
        result = await self._session.execute(
            select(TrainerPlayerLink.trainer_id, PlayerProfile.id)
            .join(PlayerProfile, PlayerProfile.id == TrainerPlayerLink.player_profile_id)
            .where(
                TrainerPlayerLink.status == LinkStatus.ACTIVE,
                PlayerProfile.is_active.is_(True),
                or_(PlayerProfile.owner_user_id == user_id, PlayerProfile.login_user_id == user_id),
            )
            .order_by(PlayerProfile.id)
        )
        grouped: dict[UUID, list[UUID]] = {}
        for trainer_id, profile_id in result.all():
            grouped.setdefault(trainer_id, []).append(profile_id)
        return grouped


def _own_profile_clause(user_id: UUID) -> ColumnElement[bool]:
    """Decision P2-D11: the adult's own profile, or the profile a child logs in as."""
    return or_(
        and_(PlayerProfile.owner_user_id == user_id, PlayerProfile.is_dependent.is_(False)),
        PlayerProfile.login_user_id == user_id,
    )
