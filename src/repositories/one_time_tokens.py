from datetime import datetime
from typing import Any, cast
from uuid import UUID

from sqlalchemy import CursorResult, delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.enums import OneTimeTokenPurpose
from src.models.identity import OneTimeToken


class OneTimeTokenRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    def add(self, token: OneTimeToken) -> None:
        self._session.add(token)

    async def supersede_open(
        self, user_id: UUID, purpose: OneTimeTokenPurpose, now: datetime
    ) -> None:
        """Only the latest link works (architect section 2)."""
        await self._session.execute(
            update(OneTimeToken)
            .where(
                OneTimeToken.user_id == user_id,
                OneTimeToken.purpose == purpose,
                OneTimeToken.used_at.is_(None),
            )
            .values(used_at=now, delivery_ciphertext=None)
            .execution_options(synchronize_session=False)
        )

    async def find_open(
        self, token_hash: str, purpose: OneTimeTokenPurpose, now: datetime
    ) -> OneTimeToken | None:
        """Non-consuming lookup; the later `consume` stays the authoritative check."""
        result = await self._session.execute(
            select(OneTimeToken).where(
                OneTimeToken.token_hash == token_hash,
                OneTimeToken.purpose == purpose,
                OneTimeToken.used_at.is_(None),
                OneTimeToken.expires_at > now,
            )
        )
        return result.scalar_one_or_none()

    async def consume(
        self, token_hash: str, purpose: OneTimeTokenPurpose, now: datetime
    ) -> OneTimeToken | None:
        """Atomic UPDATE ... RETURNING; wrong, used and expired tokens all return None."""
        result = await self._session.execute(
            update(OneTimeToken)
            .where(
                OneTimeToken.token_hash == token_hash,
                OneTimeToken.purpose == purpose,
                OneTimeToken.used_at.is_(None),
                OneTimeToken.expires_at > now,
            )
            .values(used_at=now, delivery_ciphertext=None)
            .returning(OneTimeToken)
            .execution_options(populate_existing=True)
        )
        return result.scalar_one_or_none()

    async def get_by_id(self, token_id: UUID) -> OneTimeToken | None:
        return await self._session.get(OneTimeToken, token_id)

    async def delete_expired(self, cutoff: datetime, limit: int) -> int:
        due = (
            select(OneTimeToken.id)
            .where(OneTimeToken.expires_at < cutoff)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        result = await self._session.execute(
            delete(OneTimeToken)
            .where(OneTimeToken.id.in_(due))
            .execution_options(synchronize_session=False)
        )
        return cast("CursorResult[Any]", result).rowcount
