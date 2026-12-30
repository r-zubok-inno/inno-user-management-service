from collections.abc import Sequence
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.pagination import PageRequest
from src.models.content import ContentItem
from src.repositories.keyset import keyset_after


class ContentRepository:
    """Every read takes the tenant id."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def list_for_trainer(self, trainer_id: UUID, page: PageRequest) -> Sequence[ContentItem]:
        result = await self._session.execute(
            select(ContentItem)
            .where(
                ContentItem.trainer_id == trainer_id,
                keyset_after(ContentItem.created_at, ContentItem.id, page.after),
            )
            .order_by(ContentItem.created_at, ContentItem.id)
            .limit(page.fetch_size)
        )
        return result.scalars().all()
