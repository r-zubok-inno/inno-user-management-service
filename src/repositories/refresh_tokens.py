from dataclasses import dataclass
from datetime import datetime
from typing import Any, cast
from uuid import UUID

from sqlalchemy import CursorResult, delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.identity import RefreshToken


@dataclass(frozen=True)
class PurgeBatch:
    selected: int  # below the limit: no expired row is left to select
    deleted: int


class RefreshTokenRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    def add(self, token: RefreshToken) -> None:
        self._session.add(token)

    async def flush(self) -> None:
        await self._session.flush()

    async def get_by_id(self, token_id: UUID) -> RefreshToken | None:
        return await self._session.get(RefreshToken, token_id)

    async def get_by_hash(self, token_hash: str) -> RefreshToken | None:
        result = await self._session.execute(
            select(RefreshToken).where(RefreshToken.token_hash == token_hash)
        )
        return result.scalar_one_or_none()

    async def get_by_hash_for_update(self, token_hash: str) -> RefreshToken | None:
        result = await self._session.execute(
            select(RefreshToken)
            .where(RefreshToken.token_hash == token_hash)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        return result.scalar_one_or_none()

    async def list_for_user(self, user_id: UUID) -> list[RefreshToken]:
        result = await self._session.execute(
            select(RefreshToken)
            .where(RefreshToken.user_id == user_id)
            .order_by(RefreshToken.token_hash)
            .execution_options(populate_existing=True)
        )
        return list(result.scalars())

    async def revoke_family(self, family_id: UUID, now: datetime) -> None:
        await self._session.execute(
            update(RefreshToken)
            .where(RefreshToken.family_id == family_id, RefreshToken.revoked_at.is_(None))
            .values(revoked_at=now)
            .execution_options(synchronize_session=False)
        )

    async def revoke_user_families(
        self, user_id: UUID, now: datetime, *, except_family_id: UUID | None = None
    ) -> None:
        statement = (
            update(RefreshToken)
            .where(RefreshToken.user_id == user_id, RefreshToken.revoked_at.is_(None))
            .values(revoked_at=now)
            .execution_options(synchronize_session=False)
        )
        if except_family_id is not None:
            statement = statement.where(RefreshToken.family_id != except_family_id)
        await self._session.execute(statement)

    async def purge_expired(self, cutoff: datetime, limit: int) -> PurgeBatch:
        """Rows locked by a live refresh or revocation are left for the next run."""
        due = await self._session.execute(
            select(RefreshToken.id)
            .where(RefreshToken.expires_at < cutoff)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        ids = list(due.scalars())
        selected = len(ids)
        # Nulling `successor_id` below locks the predecessor: waiting for it can deadlock with a
        # revocation that holds it and wants the successor. Such successors stay for the next run.
        predecessors = (
            await self._session.execute(
                select(RefreshToken.id, RefreshToken.successor_id).where(
                    RefreshToken.successor_id.in_(ids)
                )
            )
        ).all()
        locked = await self._session.execute(
            select(RefreshToken.id)
            .where(RefreshToken.id.in_([row.id for row in predecessors]))
            .with_for_update(skip_locked=True)
        )
        locked_ids = set(locked.scalars())
        blocked = {row.successor_id for row in predecessors if row.id not in locked_ids}
        ids = [token_id for token_id in ids if token_id not in blocked]
        if not ids:
            return PurgeBatch(selected=selected, deleted=0)
        # A predecessor outside this batch would block the delete (`successor_id` is RESTRICT).
        await self._session.execute(
            update(RefreshToken)
            .where(RefreshToken.successor_id.in_(ids))
            .values(successor_id=None)
            .execution_options(synchronize_session=False)
        )
        await self._session.execute(
            delete(RefreshToken)
            .where(RefreshToken.id.in_(ids))
            .execution_options(synchronize_session=False)
        )
        return PurgeBatch(selected=selected, deleted=len(ids))

    async def clear_stale_grace(self, consumed_before: datetime, limit: int) -> int:
        """Defence in depth: the decrypt-time check is the real limit."""
        due = (
            select(RefreshToken.id)
            .where(
                RefreshToken.consumed_at < consumed_before,
                RefreshToken.grace_ciphertext.is_not(None),
            )
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        result = await self._session.execute(
            update(RefreshToken)
            .where(RefreshToken.id.in_(due))
            .values(grace_ciphertext=None)
            .execution_options(synchronize_session=False)
        )
        return cast("CursorResult[Any]", result).rowcount
