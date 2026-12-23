from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager

from sqlalchemy import event
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from src.core.ports import JobQueue
from src.db.errors import translate_integrity_error
from src.db.redaction import redact_driver_error

SessionFactory = Callable[[], AbstractAsyncContextManager[AsyncSession]]

_CONNECT_TIMEOUT_SECONDS = 5  # asyncpg default is 60 s; fail fast when the database is gone


def create_engine(database_url: str) -> AsyncEngine:
    engine = create_async_engine(
        database_url,
        pool_pre_ping=True,
        hide_parameters=True,  # error messages reach the logs; parameters hold personal data
        connect_args={"timeout": _CONNECT_TIMEOUT_SECONDS},
    )
    # hide_parameters does not cover the driver's own message
    event.listen(engine.sync_engine, "handle_error", redact_driver_error)
    return engine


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
        except BaseException as exc:
            self._queue.discard()
            if isinstance(exc, IntegrityError) and (translated := translate_integrity_error(exc)):
                raise translated from exc
            raise
        await self._queue.flush()
