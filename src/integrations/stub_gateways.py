from collections.abc import Sequence
from datetime import timedelta
from uuid import UUID

from src.core.errors import DomainError, ErrorCode
from src.core.ports import PresignedUpload, StoredObject


class NoCommitmentsRsvpGateway:
    """Until Epic-02 exists nothing can be booked, so nothing blocks a link removal."""

    async def has_future_paid_commitments(
        self, *, player_profile_id: UUID, trainer_ids: Sequence[UUID]
    ) -> bool:
        return False


class UnconfiguredObjectStorage:
    """Decision P2-D5: no object store is chosen yet. Every I/O call is a 502."""

    async def presign_upload(
        self, *, key: str, content_type: str, size_bytes: int, expires_in: timedelta
    ) -> PresignedUpload:
        raise _not_available()

    async def describe(self, key: str) -> StoredObject | None:
        raise _not_available()

    async def scan(self, key: str) -> bool:
        raise _not_available()

    async def delete(self, key: str) -> None:
        raise _not_available()

    def url_for(self, key: str) -> str | None:
        return None


def _not_available() -> DomainError:
    return DomainError(ErrorCode.NOT_AVAILABLE, "Object storage is not configured.")
