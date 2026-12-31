from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Protocol
from uuid import UUID

from src.core.errors import DomainError


class Clock(Protocol):
    def now(self) -> datetime: ...


class JobName(StrEnum):
    SEND_PASSWORD_RESET = "send_password_reset"
    SEND_VERIFICATION_EMAIL = "send_verification_email"
    SEND_WELCOME_EMAIL = "send_welcome_email"
    SEND_EMAIL_CHANGE = "send_email_change"
    SEND_TRAINER_INVITE = "send_trainer_invite"
    PURGE_ERASURE_LEDGER = "purge_erasure_ledger"
    PURGE_ERASED_OBJECTS = "purge_erased_objects"
    NOTIFY_PARENT_APPROVAL_REQUEST = "notify_parent_approval_request"
    NOTIFY_CHILD_DECISION = "notify_child_decision"
    NOTIFY_PARENT_SHARE_LINK_BLOCKED = "notify_parent_share_link_blocked"


class JobQueue(Protocol):
    """Buffers jobs until the surrounding transaction commits (BR-015, architect section 4)."""

    def enqueue_after_commit(self, job: JobName, *, job_id: str, **kwargs: str | int) -> None: ...

    async def flush(self) -> None: ...

    def discard(self) -> None: ...


class EmailTemplate(StrEnum):
    PASSWORD_RESET = "password_reset"
    EMAIL_VERIFICATION = "email_verification"
    WELCOME = "welcome"
    EMAIL_CHANGE = "email_change"
    TRAINER_INVITE = "trainer_invite"
    APPROVAL_REQUEST = "approval_request"
    CHILD_DECISION = "child_decision"
    SHARE_LINK_BLOCKED = "share_link_blocked"


class EmailDeliveryError(Exception):
    """Raised by an EmailSender when delivery failed and a retry may succeed.

    The message must not contain the recipient address: ARQ can keep job exceptions in Redis.
    """


class EmailSender(Protocol):
    """Reports delivery failures only as EmailDeliveryError (architect L-2)."""

    async def send(self, *, to: str, template: EmailTemplate, link: str) -> None: ...


class RsvpGateway(Protocol):
    """Epic-02 boundary (decision P2-D6): blocks removing a dependent from trainers.

    One call covers every trainer link of the player. The unlink calls it again while
    holding the link lock, so it must only read, take no identity locks, see committed bookings,
    and be bounded by a timeout.
    """

    async def future_paid_commitment_ids(
        self, *, player_profile_id: UUID, trainer_ids: Sequence[UUID]
    ) -> Sequence[UUID]:
        """Ids of the RSVPs that block removal; empty means none."""
        ...


EVENT_RSVP = "event_rsvp"  # purchase subject type


class PurchaseNotChargedError(DomainError):
    """The only failure that proves no charge exists for the `approval_id`.

    Raise it only when no earlier or in-flight call can have charged or still can.
    """


class ChargeState(StrEnum):
    CHARGED = "charged"
    NOT_CHARGED = "not_charged"


class PurchaseGateway(Protocol):
    """Epic-02/05 boundary (P4-D2): executes a purchase the parent approved.

    The adapter MUST be idempotent by `approval_id`: the caller's commit can fail after this
    call succeeded. An adapter for an external
    service MUST NOT use the caller's database session; the local ledger adapter joins it so
    both commit or roll back together.

    Raise `PurchaseNotChargedError` when nothing was charged. Every other exception means the
    outcome is unknown: the approval cannot be denied or expired until it is settled.
    """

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
    ) -> None: ...

    async def cancel(self, *, approval_id: UUID) -> ChargeState:
        """Stop a purchase that must not be attempted again.

        Used to settle an unknown outcome. It can be repeated for one `approval_id`.
        `NOT_CHARGED` guarantees that no charge exists and none can happen later: a later
        `complete` for this `approval_id` MUST raise `PurchaseNotChargedError`.
        """
        ...


class CampSubmissionReader(Protocol):
    """Epic-08 boundary (G-06). The payload is undefined, so nothing is read from it yet."""

    async def ensure_readable(self, submission_id: UUID) -> None:
        """Raises `DomainError(NOT_AVAILABLE)` while Epic-08 is absent."""
        ...


@dataclass(frozen=True)
class PresignedUpload:
    url: str
    headers: Mapping[str, str]
    expires_at: datetime


@dataclass(frozen=True)
class StoredObject:
    size_bytes: int
    head: bytes  # first bytes of the object, enough for a magic-number check


class ObjectStorageError(Exception):
    """Raised by an ObjectStorage adapter when the store call failed and a retry may succeed."""


class ObjectStorage(Protocol):
    """Clients send file bytes straight to the store with a presigned upload, never to this API.

    The API itself reads an object only to validate it (`read`, logos) and writes only the
    accepted bytes (`write`).

    Adapter requirements:
    - A presigned upload must not be able to overwrite an existing object (for example a signed
      `If-None-Match: *` header), or content could change after validation.
    - Keys under `uploads/` hold unvalidated bytes and are never public.
    - Keys under `avatars/` are uploaded by the client too and hold unvalidated bytes until
      confirm, under the same prefix as confirmed ones. So the prefix has no public read:
      `url_for` returns an expiring signed URL for an avatar.
    - `url_for` is only called for published logos and confirmed avatars.
    - A published SVG is served with `Content-Security-Policy: default-src 'none'`.
    """

    async def presign_upload(
        self, *, key: str, content_type: str, size_bytes: int, expires_in: timedelta
    ) -> PresignedUpload: ...

    async def describe(self, key: str) -> StoredObject | None: ...

    async def scan(self, key: str) -> bool:
        """Virus-scan hook point (SEC-03). True means clean."""
        ...

    async def read(self, key: str, *, max_bytes: int) -> bytes | None:
        """The object, never more than `max_bytes` of it. None when missing."""
        ...

    async def write(self, key: str, data: bytes, *, content_type: str) -> None:
        """Server-side publish of validated bytes, under a key outside `uploads/`."""
        ...

    async def delete(self, key: str) -> None: ...

    async def delete_prefix(self, prefix: str) -> None:
        """Every object under `prefix`, including all versions if the bucket is versioned."""
        ...

    def url_for(self, key: str) -> str | None: ...
