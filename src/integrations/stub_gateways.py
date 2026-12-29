from collections.abc import Sequence
from datetime import timedelta
from uuid import UUID

from src.core.errors import DomainError, ErrorCode
from src.core.ports import (
    ChargeState,
    PresignedUpload,
    PurchaseNotChargedError,
    StoredObject,
)


class NoCommitmentsRsvpGateway:
    """Until Epic-02 exists nothing can be booked, so nothing blocks a link removal."""

    async def future_paid_commitment_ids(
        self, *, player_profile_id: UUID, trainer_ids: Sequence[UUID]
    ) -> Sequence[UUID]:
        return []


class UnavailablePurchaseGateway:
    """Until Epic-02/05 exist nothing can be charged, so nothing can be approved."""

    async def complete(
        self,
        *,
        approval_id: UUID,
        player_profile_id: UUID,
        trainer_id: UUID,
        subject_type: str,
        subject_id: UUID,
        amount_cents: int | None,
        token_amount: int | None,
    ) -> None:
        raise PurchaseNotChargedError(ErrorCode.NOT_AVAILABLE, "Purchases are not available yet.")

    async def cancel(self, *, approval_id: UUID) -> ChargeState:
        return ChargeState.NOT_CHARGED


class UnavailableCampSubmissionReader:
    """Until Epic-08 exists there is no submission to read."""

    async def ensure_readable(self, submission_id: UUID) -> None:
        raise DomainError(ErrorCode.NOT_AVAILABLE, "Camp registration is not available yet.")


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

    async def read(self, key: str, *, max_bytes: int) -> bytes | None:
        raise _not_available()

    async def write(self, key: str, data: bytes, *, content_type: str) -> None:
        raise _not_available()

    async def delete(self, key: str) -> None:
        raise _not_available()

    async def delete_prefix(self, prefix: str) -> None:
        raise _not_available()

    def url_for(self, key: str) -> str | None:
        return None


def _not_available() -> DomainError:
    return DomainError(ErrorCode.NOT_AVAILABLE, "Object storage is not configured.")
