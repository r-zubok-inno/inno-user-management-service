from uuid import UUID

from src.core.pagination import Cursor, PageRequest, build_page
from src.db.session import UnitOfWork
from src.models.content import ContentItem
from src.repositories.content import ContentRepository


class ContentService:
    def __init__(self, *, uow: UnitOfWork, content: ContentRepository) -> None:
        self._uow = uow
        self._content = content

    async def list_for_trainer(
        self, trainer_id: UUID, page: PageRequest
    ) -> tuple[list[ContentItem], str | None]:
        async with self._uow.begin():
            rows = await self._content.list_for_trainer(trainer_id, page)
        return build_page(rows, page.limit, key=lambda row: Cursor(row.created_at, row.id))
