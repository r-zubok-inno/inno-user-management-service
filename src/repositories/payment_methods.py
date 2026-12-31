from collections.abc import Sequence
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.pagination import PageRequest
from src.models.commerce import PaymentMethod
from src.repositories.keyset import keyset_after


class PaymentMethodRepository:
    """Every read is filtered by the owner: there is no bare get."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def add(self, method: PaymentMethod) -> None:
        self._session.add(method)
        await self._session.flush()  # loads the server defaults

    async def find_active(self, user_id: UUID, provider_token: str) -> PaymentMethod | None:
        result = await self._session.execute(
            select(PaymentMethod).where(
                PaymentMethod.user_id == user_id,
                PaymentMethod.provider_token == provider_token,
                PaymentMethod.is_active.is_(True),
            )
        )
        return result.scalar_one_or_none()

    async def get_active(self, user_id: UUID, method_id: UUID) -> PaymentMethod | None:
        result = await self._session.execute(
            select(PaymentMethod).where(
                PaymentMethod.id == method_id,
                PaymentMethod.user_id == user_id,
                PaymentMethod.is_active.is_(True),
            )
        )
        return result.scalar_one_or_none()

    async def list_active(self, user_id: UUID, page: PageRequest) -> Sequence[PaymentMethod]:
        result = await self._session.execute(
            select(PaymentMethod)
            .where(
                PaymentMethod.user_id == user_id,
                PaymentMethod.is_active.is_(True),
                keyset_after(PaymentMethod.created_at, PaymentMethod.id, page.after),
            )
            .order_by(PaymentMethod.created_at, PaymentMethod.id)
            .limit(page.fetch_size)
        )
        return result.scalars().all()
