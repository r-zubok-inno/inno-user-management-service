from dataclasses import dataclass
from datetime import date, datetime
from uuid import UUID

from src.core.context import RequestContext


@dataclass(frozen=True)
class ErasureResult:
    user_id: UUID
    erased_at: datetime
    legal_retention_until: date
    erased_dependent_count: int


class ErasureService:
    async def erase(
        self, *, admin_id: UUID, target_id: UUID, reason: str | None, ctx: RequestContext
    ) -> ErasureResult:
        raise NotImplementedError  # Task 12
