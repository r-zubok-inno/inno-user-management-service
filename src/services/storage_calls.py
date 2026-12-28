"""Bounded object store calls, shared by every service that handles uploads."""

from asyncio import timeout
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from structlog import get_logger

from src.core.errors import DomainError, ErrorCode
from src.core.ports import ObjectStorage, ObjectStorageError

_STORAGE_TIMEOUT_SECONDS = 10.0  # per call; a virus scan of 5 MB needs more than a lookup
_logger = get_logger(__name__)


@asynccontextmanager
async def storage_call() -> AsyncIterator[None]:
    """Bounds one store call and reports its failure as 502."""
    try:
        async with timeout(_STORAGE_TIMEOUT_SECONDS):
            yield
    except (ObjectStorageError, TimeoutError) as exc:
        _logger.warning("storage.failed", error_type=type(exc).__name__)
        raise DomainError(ErrorCode.NOT_AVAILABLE, "Object storage did not respond.") from exc


async def discard_object(storage: ObjectStorage, object_key: str) -> None:
    """Best effort: a leftover object must not turn a finished request into a 500."""
    try:
        async with timeout(_STORAGE_TIMEOUT_SECONDS):
            await storage.delete(object_key)
    except ObjectStorageError, TimeoutError:
        _logger.warning("storage.delete_failed", object_key=object_key)
