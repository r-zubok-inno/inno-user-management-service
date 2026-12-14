from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy.ext.asyncio import AsyncSession

from src.db.session import SessionFactory


def borrow(session: AsyncSession) -> SessionFactory:
    """Session factory that hands out the savepoint-bound test session and never closes it."""

    @asynccontextmanager
    async def _borrowed() -> AsyncIterator[AsyncSession]:
        yield session

    return _borrowed
