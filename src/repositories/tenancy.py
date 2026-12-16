from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy import CompoundSelect, and_, func, or_, select, union
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from src.models.enums import LinkStatus, UserStatus
from src.models.identity import User
from src.models.profiles import (
    CoachProfile,
    PlayerProfile,
    ShareLink,
    TrainerPlayerLink,
    TrainerProfile,
)


@dataclass(frozen=True)
class TrainerContextRow:
    trainer_id: UUID
    business_name: str
    slug: str
    logo_key: str | None


@dataclass(frozen=True)
class TrainerOccupancy:
    active_player_links: int
    active_coaches: int
    active_share_links: int

    @property
    def is_empty(self) -> bool:
        return not (self.active_player_links or self.active_coaches or self.active_share_links)

    def as_error_details(self) -> dict[str, str]:
        """Counts only: no player or coach ids or names (GDPR)."""
        return {
            "active_player_links": str(self.active_player_links),
            "active_coaches": str(self.active_coaches),
            "active_share_links": str(self.active_share_links),
        }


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
                own_profile_clause(user_id),
            )
            .group_by(TrainerPlayerLink.trainer_id)
            .order_by(func.max(TrainerPlayerLink.linked_at).desc())
        )
        return list(result.scalars())

    async def trainer_occupancy(self, trainer_id: UUID, *, now: datetime) -> TrainerOccupancy:
        """Three counts in one statement (TASK-002 R-02). Call after locking the trainer row."""
        links = (
            select(func.count())
            .select_from(TrainerPlayerLink)
            .where(
                TrainerPlayerLink.trainer_id == trainer_id,
                TrainerPlayerLink.status == LinkStatus.ACTIVE,
            )
            .scalar_subquery()
        )
        coaches = (
            select(func.count())
            .select_from(CoachProfile)
            .where(CoachProfile.trainer_id == trainer_id, CoachProfile.is_active.is_(True))
            .scalar_subquery()
        )
        share_links = (
            select(func.count())
            .select_from(ShareLink)
            .where(ShareLink.trainer_id == trainer_id, redeemable_share_link_clause(now))
            .scalar_subquery()
        )
        row = (await self._session.execute(select(links, coaches, share_links))).one()
        return TrainerOccupancy(*row)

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

    async def tenant_user_ids(self, trainer_id: UUID) -> list[UUID]:
        """Users whose cached tenant context can change with the trainer status (D-08).

        Only active links of active profiles and active coaches: ended links and inactive coaches
        already cache `context_valid = false` and do not depend on the trainer status.
        """
        active_links = (
            TrainerPlayerLink.trainer_id == trainer_id,
            TrainerPlayerLink.status == LinkStatus.ACTIVE,
            PlayerProfile.is_active.is_(True),
        )
        owners = (
            select(PlayerProfile.owner_user_id)
            .join(TrainerPlayerLink, TrainerPlayerLink.player_profile_id == PlayerProfile.id)
            .where(*active_links)
        )
        child_logins = (
            select(PlayerProfile.login_user_id)
            .join(TrainerPlayerLink, TrainerPlayerLink.player_profile_id == PlayerProfile.id)
            .where(*active_links, PlayerProfile.login_user_id.is_not(None))
        )
        coaches = select(CoachProfile.user_id).where(
            CoachProfile.trainer_id == trainer_id, CoachProfile.is_active.is_(True)
        )
        tenant_users: CompoundSelect[tuple[UUID]] = union(owners, child_logins, coaches)
        rows = await self._session.execute(tenant_users)
        return [UUID(str(row[0])) for row in rows.all()]


def redeemable_share_link_clause(now: datetime) -> ColumnElement[bool]:
    """The one definition of "can still be redeemed". Redemption and erasure must both use it."""
    return and_(
        ShareLink.is_active.is_(True),
        or_(ShareLink.expires_at.is_(None), ShareLink.expires_at > now),
        or_(ShareLink.max_uses.is_(None), ShareLink.use_count < ShareLink.max_uses),
    )


def own_profile_clause(user_id: UUID) -> ColumnElement[bool]:
    """Decision P2-D11: the adult's own profile, or the profile a child logs in as."""
    return or_(
        and_(PlayerProfile.owner_user_id == user_id, PlayerProfile.is_dependent.is_(False)),
        PlayerProfile.login_user_id == user_id,
    )
