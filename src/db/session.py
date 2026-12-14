from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from src.core.ports import JobQueue
from src.db.errors import translate_integrity_error

SessionFactory = Callable[[], AbstractAsyncContextManager[AsyncSession]]


def create_engine(database_url: str) -> AsyncEngine:
    return create_async_engine(database_url, pool_pre_ping=True)


def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    # expire_on_commit=False: objects stay usable after commit (no implicit lazy IO in async code).
    return async_sessionmaker(engine, expire_on_commit=False)


class UnitOfWork:
    """Owns the transaction; flushes buffered jobs only after a successful commit."""

    def __init__(self, session: AsyncSession, queue: JobQueue) -> None:
        self._session = session
        self._queue = queue

    @property
    def session(self) -> AsyncSession:
        return self._session

    @asynccontextmanager
    async def begin(self) -> AsyncIterator[AsyncSession]:
        try:
            async with self._session.begin():
                yield self._session
        except IntegrityError as exc:
            self._queue.discard()
            translated = translate_integrity_error(exc)
            if translated is None:
                raise
            raise translated from exc
        except BaseException:
            self._queue.discard()
            raise
        await self._queue.flush()
