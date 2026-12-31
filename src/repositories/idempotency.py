from datetime import datetime
from typing import Any, cast
from uuid import UUID, uuid7

from sqlalchemy import CursorResult, Select, delete, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.approvals import IdempotencyKey


class IdempotencyRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def reserve(
        self, principal_id: UUID, key: str, endpoint: str, request_hash: str, *, now: datetime
    ) -> IdempotencyKey | None:
        """None: reserved by this transaction. A row: the key was already used.

        ON CONFLICT waits for a concurrent holder to commit or roll back.
        """
        inserted = await self._session.execute(
            insert(IdempotencyKey)
            .values(
                id=uuid7(),
                principal_id=principal_id,
                key=key,
                endpoint=endpoint,
                request_hash=request_hash,
                created_at=now,
            )
            .on_conflict_do_nothing(index_elements=["principal_id", "key"])
            .returning(IdempotencyKey.id)
        )
        if inserted.scalar_one_or_none() is not None:
            return None
        result = await self._session.execute(self._by_key(principal_id, key))
        return result.scalar_one()

    async def complete(
        self, principal_id: UUID, key: str, *, status: int, body: dict[str, str | int | None]
    ) -> None:
        await self._session.execute(
            update(IdempotencyKey)
            .where(IdempotencyKey.principal_id == principal_id, IdempotencyKey.key == key)
            .values(response_status=status, response_body=body)
        )

    async def release(self, principal_id: UUID, key: str) -> None:
        await self._session.execute(
            delete(IdempotencyKey).where(
                IdempotencyKey.principal_id == principal_id, IdempotencyKey.key == key
            )
        )

    async def delete_older_than(self, cutoff: datetime, limit: int) -> int:
        due = select(IdempotencyKey.id).where(IdempotencyKey.created_at < cutoff).limit(limit)
        result = await self._session.execute(
            delete(IdempotencyKey)
            .where(IdempotencyKey.id.in_(due))
            .execution_options(synchronize_session=False)
        )
        return cast("CursorResult[Any]", result).rowcount

    def _by_key(self, principal_id: UUID, key: str) -> Select[IdempotencyKey]:
        return select(IdempotencyKey).where(
            IdempotencyKey.principal_id == principal_id, IdempotencyKey.key == key
        )
