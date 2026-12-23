from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.pagination import PageRequest
from src.models.enums import ShareLinkKind, UserStatus
from src.models.identity import User
from src.models.profiles import ShareLink, ShareLinkEvent, TrainerProfile
from src.repositories.keyset import keyset_after
from src.repositories.tenancy import redeemable_share_link_clause


@dataclass(frozen=True)
class RedeemableLink:
    link: ShareLink
    trainer: TrainerProfile


class ShareLinkRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    def add(self, link: ShareLink) -> None:
        self._session.add(link)

    def add_event(self, event: ShareLinkEvent) -> None:
        self._session.add(event)

    async def flush(self) -> None:
        """Loads the server defaults (created_at, use_count, is_active) onto new rows."""
        await self._session.flush()

    async def refresh(self, link: ShareLink) -> None:
        await self._session.refresh(link)

    async def get_for_trainer(self, trainer_id: UUID, link_id: UUID) -> ShareLink | None:
        result = await self._session.execute(
            select(ShareLink).where(ShareLink.id == link_id, ShareLink.trainer_id == trainer_id)
        )
        return result.scalar_one_or_none()

    async def find_redeemable(self, code: str, *, now: datetime) -> RedeemableLink | None:
        """None for an unknown, inactive, expired or exhausted code, or an inactive trainer."""
        result = await self._session.execute(
            select(ShareLink, TrainerProfile)
            .join(TrainerProfile, TrainerProfile.user_id == ShareLink.trainer_id)
            .join(User, User.id == ShareLink.trainer_id)
            .where(
                ShareLink.code == code,
                User.status == UserStatus.ACTIVE,
                redeemable_share_link_clause(now),
            )
        )
        row = result.one_or_none()
        return None if row is None else RedeemableLink(row[0], row[1])

    async def list_for_trainer(
        self,
        trainer_id: UUID,
        page: PageRequest,
        *,
        kind: ShareLinkKind | None,
        is_active: bool | None,
    ) -> list[ShareLink]:
        statement = select(ShareLink).where(
            ShareLink.trainer_id == trainer_id,
            keyset_after(ShareLink.created_at, ShareLink.id, page.after),
        )
        if kind is not None:
            statement = statement.where(ShareLink.kind == kind)
        if is_active is not None:
            statement = statement.where(ShareLink.is_active.is_(is_active))
        result = await self._session.execute(
            statement.order_by(ShareLink.created_at, ShareLink.id).limit(page.fetch_size)
        )
        return list(result.scalars())
