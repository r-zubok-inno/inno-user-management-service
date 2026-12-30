from uuid import UUID

from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.audit import AuditLog


class AuditRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    def add(self, entry: AuditLog) -> None:
        self._session.add(entry)

    async def has_entry(
        self, action: str, *, target_type: str, target_id: UUID, key: str, value: str
    ) -> bool:
        """Whether a row for this target carries `metadata[key] == value`."""
        result = await self._session.execute(
            select(
                exists().where(
                    AuditLog.target_type == target_type,
                    AuditLog.target_id == target_id,
                    AuditLog.action == action,
                    AuditLog.metadata_[key].astext == value,
                )
            )
        )
        return bool(result.scalar_one())
