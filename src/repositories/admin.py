from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import Text, cast, literal_column, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from src.core.pagination import PageRequest
from src.models.enums import LinkStatus, Role, UserStatus
from src.models.identity import Profile, User, UserStatusChange
from src.models.profiles import CoachProfile, PlayerProfile, TrainerPlayerLink, TrainerProfile
from src.repositories.keyset import keyset_after

# These two expressions must stay identical to the index definitions in migration 0004,
# otherwise the planner cannot use ix_users_email_trgm / ix_profiles_full_name_trgm.
_EMAIL_TEXT = cast(User.email, Text)
_FULL_NAME = Profile.first_name + literal_column("' '") + Profile.last_name


@dataclass(frozen=True)
class UserFilter:
    role: Role | None = None
    status: UserStatus | None = None
    trainer_id: UUID | None = None
    query: str | None = None


class AdminRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    def add_trainer_profile(self, row: TrainerProfile) -> None:
        self._session.add(row)

    async def flush(self) -> None:
        await self._session.flush()

    async def list_users(
        self, user_filter: UserFilter, page: PageRequest
    ) -> list[tuple[User, Profile]]:
        statement = (
            select(User, Profile)
            .join(Profile, Profile.user_id == User.id)
            .where(keyset_after(User.created_at, User.id, page.after))
            .order_by(User.created_at, User.id)
            .limit(page.fetch_size)
        )
        if user_filter.role is not None:
            statement = statement.where(User.role == user_filter.role)
        if user_filter.status is not None:
            statement = statement.where(User.status == user_filter.status)
        if user_filter.trainer_id is not None:
            statement = statement.where(_in_tenant(user_filter.trainer_id))
        if user_filter.query is not None:
            pattern = like_pattern(user_filter.query)
            statement = statement.where(
                or_(
                    _EMAIL_TEXT.ilike(pattern, escape="\\"),
                    _FULL_NAME.ilike(pattern, escape="\\"),
                )
            )
        result = await self._session.execute(statement)
        return [(row[0], row[1]) for row in result.all()]

    def add_status_change(self, row: UserStatusChange) -> None:
        self._session.add(row)

    async def trainer_profile(self, user_id: UUID) -> TrainerProfile | None:
        return await self._session.get(TrainerProfile, user_id)

    async def coach_profile(self, user_id: UUID) -> CoachProfile | None:
        result = await self._session.execute(
            select(CoachProfile)
            .where(CoachProfile.user_id == user_id)
            .order_by(CoachProfile.is_active.desc(), CoachProfile.joined_at.desc())
            .limit(1)
        )
        return result.scalar_one_or_none()


def like_pattern(query: str) -> str:
    """Escape LIKE wildcards: the admin typed a literal, not a pattern."""
    escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _in_tenant(trainer_id: UUID) -> ColumnElement[bool]:
    coach = (
        select(CoachProfile.id)
        .where(
            CoachProfile.user_id == User.id,
            CoachProfile.trainer_id == trainer_id,
            CoachProfile.is_active.is_(True),
        )
        .correlate(User)
        .exists()
    )
    player = (
        select(TrainerPlayerLink.id)
        .join(PlayerProfile, PlayerProfile.id == TrainerPlayerLink.player_profile_id)
        .where(
            TrainerPlayerLink.trainer_id == trainer_id,
            TrainerPlayerLink.status == LinkStatus.ACTIVE,
            or_(PlayerProfile.owner_user_id == User.id, PlayerProfile.login_user_id == User.id),
        )
        .correlate(User)
        .exists()
    )
    return or_(User.id == trainer_id, coach, player)
