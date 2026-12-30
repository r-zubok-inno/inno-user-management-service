from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from uuid import UUID

from sqlalchemy import exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.pagination import PageRequest
from src.models.enums import LinkSource, LinkStatus, UserStatus
from src.models.identity import User
from src.models.profiles import PlayerProfile, TrainerPlayerLink, TrainerProfile
from src.repositories.keyset import keyset_after
from src.repositories.tenancy import own_profile_clause


@dataclass(frozen=True)
class LinkRow:
    player_profile_id: UUID
    trainer_id: UUID
    business_name: str
    status: LinkStatus
    linked_at: datetime
    source: LinkSource


class PlayerRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    def add(self, profile: PlayerProfile) -> None:
        self._session.add(profile)

    def add_link(self, link: TrainerPlayerLink) -> None:
        self._session.add(link)

    async def flush(self) -> None:
        """No ORM relationship ties a link to its profile, so the profile is flushed first."""
        await self._session.flush()

    async def own_profile(self, user_id: UUID) -> PlayerProfile | None:
        result = await self._session.execute(
            select(PlayerProfile)
            .where(own_profile_clause(user_id), PlayerProfile.is_active.is_(True))
            .limit(1)
        )
        return result.scalar_one_or_none()

    async def is_child_login(self, user_id: UUID) -> bool:
        result = await self._session.execute(
            select(exists().where(PlayerProfile.login_user_id == user_id))
        )
        return bool(result.scalar_one())

    async def child_profile(self, login_user_id: UUID) -> PlayerProfile | None:
        result = await self._session.execute(
            select(PlayerProfile).where(
                PlayerProfile.login_user_id == login_user_id, PlayerProfile.is_active.is_(True)
            )
        )
        return result.scalar_one_or_none()

    async def has_dependents(self, owner_id: UUID) -> bool:
        result = await self._session.execute(
            select(
                exists().where(
                    PlayerProfile.owner_user_id == owner_id,
                    PlayerProfile.is_dependent.is_(True),
                    PlayerProfile.is_active.is_(True),
                )
            )
        )
        return bool(result.scalar_one())

    async def get_owned_profile(self, owner_id: UUID, player_id: UUID) -> PlayerProfile | None:
        """Own profile or a dependent, locked for update."""
        result = await self._session.execute(
            select(PlayerProfile)
            .where(
                PlayerProfile.id == player_id,
                PlayerProfile.owner_user_id == owner_id,
                PlayerProfile.is_active.is_(True),
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        return result.scalar_one_or_none()

    async def get_owned_dependent(
        self, owner_id: UUID, player_id: UUID, *, for_update: bool = False
    ) -> PlayerProfile | None:
        statement = select(PlayerProfile).where(
            PlayerProfile.id == player_id,
            PlayerProfile.owner_user_id == owner_id,
            PlayerProfile.is_dependent.is_(True),
            PlayerProfile.is_active.is_(True),
        )
        if for_update:
            statement = statement.with_for_update().execution_options(populate_existing=True)
        return (await self._session.execute(statement)).scalar_one_or_none()

    async def get_profile(self, player_id: UUID) -> PlayerProfile | None:
        return await self._session.get(PlayerProfile, player_id)

    async def get_linked_player(self, trainer_id: UUID, player_id: UUID) -> PlayerProfile | None:
        """Trainer view (FR-052): the profile must have an ACTIVE link to this trainer."""
        result = await self._session.execute(
            select(PlayerProfile)
            .join(TrainerPlayerLink, TrainerPlayerLink.player_profile_id == PlayerProfile.id)
            .where(
                PlayerProfile.id == player_id,
                PlayerProfile.is_active.is_(True),
                TrainerPlayerLink.trainer_id == trainer_id,
                TrainerPlayerLink.status == LinkStatus.ACTIVE,
            )
        )
        return result.scalar_one_or_none()

    async def own_share_link_id(self, owner_id: UUID, trainer_id: UUID) -> UUID | None:
        """The ShareLink behind the adult's own active link with this trainer, if any."""
        result = await self._session.execute(
            select(TrainerPlayerLink.share_link_id)
            .join(PlayerProfile, PlayerProfile.id == TrainerPlayerLink.player_profile_id)
            .where(
                own_profile_clause(owner_id),
                TrainerPlayerLink.trainer_id == trainer_id,
                TrainerPlayerLink.status == LinkStatus.ACTIVE,
                TrainerPlayerLink.source == LinkSource.SHARE_LINK,
            )
            .limit(1)
        )
        return result.scalar_one_or_none()

    async def has_duplicate(
        self,
        owner_id: UUID,
        display_name: str,
        birth_date: date,
        *,
        exclude_player_id: UUID | None = None,
    ) -> bool:
        conditions = [
            PlayerProfile.owner_user_id == owner_id,
            PlayerProfile.is_active.is_(True),
            PlayerProfile.is_dependent.is_(True),
            PlayerProfile.birth_date == birth_date,
            # Fold case in Postgres on both sides so Python and SQL rules cannot disagree.
            func.lower(PlayerProfile.display_name) == func.lower(display_name),
        ]
        if exclude_player_id is not None:
            conditions.append(PlayerProfile.id != exclude_player_id)
        result = await self._session.execute(select(exists().where(*conditions)))
        return bool(result.scalar_one())

    async def list_owned_dependents(self, owner_id: UUID, page: PageRequest) -> list[PlayerProfile]:
        result = await self._session.execute(
            select(PlayerProfile)
            .where(
                PlayerProfile.owner_user_id == owner_id,
                PlayerProfile.is_dependent.is_(True),
                PlayerProfile.is_active.is_(True),
                keyset_after(PlayerProfile.created_at, PlayerProfile.id, page.after),
            )
            .order_by(PlayerProfile.created_at, PlayerProfile.id)
            .limit(page.fetch_size)
        )
        return list(result.scalars())

    async def links_for(self, profile_ids: Sequence[UUID]) -> dict[UUID, list[LinkRow]]:
        """Links shown to the owner. A trainer who is not active is hidden, not deleted."""
        result = await self._session.execute(
            select(TrainerPlayerLink, TrainerProfile.business_name)
            .join(TrainerProfile, TrainerProfile.user_id == TrainerPlayerLink.trainer_id)
            .join(User, User.id == TrainerPlayerLink.trainer_id)
            .where(
                TrainerPlayerLink.player_profile_id.in_(profile_ids),
                User.status == UserStatus.ACTIVE,
            )
            .order_by(TrainerPlayerLink.linked_at, TrainerPlayerLink.id)
        )
        grouped: dict[UUID, list[LinkRow]] = {}
        for link, business_name in result.all():
            grouped.setdefault(link.player_profile_id, []).append(
                LinkRow(
                    link.player_profile_id,
                    link.trainer_id,
                    business_name,
                    link.status,
                    link.linked_at,
                    link.source,
                )
            )
        return grouped

    async def get_link(
        self, trainer_id: UUID, player_id: UUID, *, for_update: bool = False
    ) -> TrainerPlayerLink | None:
        statement = select(TrainerPlayerLink).where(
            TrainerPlayerLink.trainer_id == trainer_id,
            TrainerPlayerLink.player_profile_id == player_id,
        )
        if for_update:
            statement = statement.with_for_update().execution_options(populate_existing=True)
        return (await self._session.execute(statement)).scalar_one_or_none()

    async def active_links(
        self, player_id: UUID, *, for_update: bool = False
    ) -> list[TrainerPlayerLink]:
        statement = (
            select(TrainerPlayerLink)
            .where(
                TrainerPlayerLink.player_profile_id == player_id,
                TrainerPlayerLink.status == LinkStatus.ACTIVE,
            )
            .execution_options(populate_existing=True)
        )
        if for_update:
            statement = statement.with_for_update()
        result = await self._session.execute(statement)
        return list(result.scalars())
