from asyncio import timeout
from collections.abc import Mapping
from datetime import timedelta
from typing import Any
from uuid import UUID

from arq import Retry
from sqlalchemy.ext.asyncio import AsyncSession
from structlog import get_logger

from src.core.config import Settings
from src.core.errors import DomainError, ErrorCode
from src.core.object_keys import user_object_prefixes
from src.core.ports import (
    Clock,
    EmailDeliveryError,
    EmailSender,
    EmailTemplate,
    JobName,
    ObjectStorage,
    ObjectStorageError,
)
from src.core.security import decrypt_delivery
from src.core.synthetic_email import is_synthetic_email
from src.db.session import SessionFactory
from src.models.enums import ApprovalStatus, OneTimeTokenPurpose, UserStatus
from src.repositories.approvals import ApprovalRepository
from src.repositories.audit import AuditRepository
from src.repositories.erasure import ErasureRepository
from src.repositories.idempotency import IdempotencyRepository
from src.repositories.impersonation import ImpersonationRepository
from src.repositories.one_time_tokens import OneTimeTokenRepository
from src.repositories.players import PlayerRepository
from src.repositories.refresh_tokens import RefreshTokenRepository
from src.repositories.users import UserRepository
from src.services.approvals import effective_status
from src.services.audit import AuditService

_logger = get_logger(__name__)
_MAX_TRIES = 5
_BACKOFF_BASE_SECONDS = 2
_SWEEP_BATCH = 500
_PURGE_BATCH = 500
_IDEMPOTENCY_RETENTION = timedelta(hours=24)  # P4-D6
_TOKEN_RETENTION = timedelta(days=7)  # architect section 2
_STORAGE_TIMEOUT_SECONDS = 30.0  # per prefix
_SWEEP_MAX_FAILURES = 3  # an outage must not use up the job timeout
_LATE_UPLOAD_WINDOW = timedelta(hours=1)  # longer than a presigned URL lives


async def send_password_reset(ctx: Mapping[str, Any], *, ott_id: str) -> None:
    await _send(
        ctx,
        ott_id,
        OneTimeTokenPurpose.PASSWORD_RESET,
        EmailTemplate.PASSWORD_RESET,
        JobName.SEND_PASSWORD_RESET,
        "reset-password",
    )


async def send_verification_email(ctx: Mapping[str, Any], *, ott_id: str) -> None:
    await _send(
        ctx,
        ott_id,
        OneTimeTokenPurpose.EMAIL_VERIFY,
        EmailTemplate.EMAIL_VERIFICATION,
        JobName.SEND_VERIFICATION_EMAIL,
        "verify-email",
    )


async def send_email_change(ctx: Mapping[str, Any], *, ott_id: str) -> None:
    await _send(
        ctx,
        ott_id,
        OneTimeTokenPurpose.EMAIL_CHANGE,
        EmailTemplate.EMAIL_CHANGE,
        JobName.SEND_EMAIL_CHANGE,
        "confirm-email-change",
    )


async def send_trainer_invite(ctx: Mapping[str, Any], *, ott_id: str) -> None:
    await _send(
        ctx,
        ott_id,
        OneTimeTokenPurpose.TRAINER_SETUP,
        EmailTemplate.TRAINER_INVITE,
        JobName.SEND_TRAINER_INVITE,
        "trainer-setup",
    )


async def send_welcome_email(ctx: Mapping[str, Any], *, user_id: str) -> None:
    """Carries no secret, so the job takes the user id and reads the address at send time."""
    settings: Settings = ctx["settings"]
    sender: EmailSender = ctx["email_sender"]
    session_factory: SessionFactory = ctx["session_factory"]
    async with session_factory() as session, session.begin():
        user = await UserRepository(session).get_by_id(UUID(user_id))
        recipient = user.email if user and user.status is UserStatus.ACTIVE else None
    if recipient is None or is_synthetic_email(recipient):
        _logger.info("job.skipped", user_id=user_id)
        return
    try:
        await sender.send(
            to=recipient, template=EmailTemplate.WELCOME, link=settings.frontend_base_url
        )
    except EmailDeliveryError as exc:
        _retry_or_give_up(ctx, exc, JobName.SEND_WELCOME_EMAIL, user_id=user_id)


async def notify_parent_approval_request(ctx: Mapping[str, Any], *, approval_id: str) -> None:
    clock: Clock = ctx["clock"]
    session_factory: SessionFactory = ctx["session_factory"]
    async with session_factory() as session, session.begin():
        approval = await ApprovalRepository(session).get(UUID(approval_id))
        recipient = None
        if approval and effective_status(approval, clock.now()) is ApprovalStatus.PENDING:
            trainer_status = await UserRepository(session).get_status(approval.trainer_id)
            # Same visibility as the pending list (H-1): no mail that points to a hidden request.
            is_listed = (
                trainer_status is UserStatus.ACTIVE or approval.charge_unconfirmed_at is not None
            )
            if is_listed:
                recipient = await _active_email(session, approval.parent_user_id)
    await _send_notice(
        ctx,
        recipient,
        EmailTemplate.APPROVAL_REQUEST,
        JobName.NOTIFY_PARENT_APPROVAL_REQUEST,
        "approvals",
        approval_id,
    )


async def notify_child_decision(ctx: Mapping[str, Any], *, approval_id: str) -> None:
    session_factory: SessionFactory = ctx["session_factory"]
    async with session_factory() as session, session.begin():
        approval = await ApprovalRepository(session).get(UUID(approval_id))
        recipient = None
        if approval is not None:
            profile = await PlayerRepository(session).get_profile(approval.player_profile_id)
            if profile is not None and profile.login_user_id is not None:
                recipient = await _active_email(session, profile.login_user_id)
    await _send_notice(
        ctx,
        recipient,
        EmailTemplate.CHILD_DECISION,
        JobName.NOTIFY_CHILD_DECISION,
        "approvals",
        approval_id,
    )


async def notify_parent_share_link_blocked(
    ctx: Mapping[str, Any], *, player_profile_id: str, share_link_id: str
) -> None:
    session_factory: SessionFactory = ctx["session_factory"]
    async with session_factory() as session, session.begin():
        profile = await PlayerRepository(session).get_profile(UUID(player_profile_id))
        recipient = None
        if profile is not None and profile.is_active:
            recipient = await _active_email(session, profile.owner_user_id)
    await _send_notice(
        ctx,
        recipient,
        EmailTemplate.SHARE_LINK_BLOCKED,
        JobName.NOTIFY_PARENT_SHARE_LINK_BLOCKED,
        "players",
        f"{player_profile_id}:{share_link_id}",
    )


async def expire_impersonation_sessions(ctx: Mapping[str, Any]) -> None:
    """Cron every 5 min. Cleanup only: `get_principal` already rejects an expired session."""
    clock: Clock = ctx["clock"]
    session_factory: SessionFactory = ctx["session_factory"]
    while True:
        async with session_factory() as session, session.begin():
            now = clock.now()
            closed = await ImpersonationRepository(session).expire_due(now, _SWEEP_BATCH)
            tokens = RefreshTokenRepository(session)
            audit = AuditService(AuditRepository(session), clock)
            for session_id, family_id, admin_id, target_id in closed:
                await tokens.revoke_family(family_id, now)
                audit.record(
                    "impersonation.expired",
                    actor_user_id=None,
                    act_user_id=admin_id,
                    target_type="user",
                    target_id=target_id,
                    metadata={"session_id": str(session_id), "trigger": "sweeper"},
                )
        if len(closed) < _SWEEP_BATCH:
            return


async def purge_erasure_ledger(ctx: Mapping[str, Any]) -> None:
    """Nightly cron. Storage limitation (GDPR): drop ledger rows once retention has ended."""
    clock: Clock = ctx["clock"]
    session_factory: SessionFactory = ctx["session_factory"]
    while True:
        async with session_factory() as session, session.begin():
            deleted = await ErasureRepository(session).delete_past_retention(
                clock.now().date(), _PURGE_BATCH
            )
        if deleted < _PURGE_BATCH:
            break
    async with session_factory() as session, session.begin():
        kept = await ErasureRepository(session).count_unpurged_past_retention(clock.now().date())
    if kept:
        _logger.warning("erasure_ledger.kept_unpurged", count=kept)


async def expire_purchase_approvals(ctx: Mapping[str, Any]) -> None:
    """Cron every 5 min. Cleanup only: decisions already treat the row as expired (R-03)."""
    clock: Clock = ctx["clock"]
    session_factory: SessionFactory = ctx["session_factory"]
    while True:
        async with session_factory() as session, session.begin():
            flipped = await ApprovalRepository(session).expire_due(clock.now(), _SWEEP_BATCH)
            audit = AuditService(AuditRepository(session), clock)
            for approval_id in flipped:
                audit.record(
                    "approval.expired",
                    actor_user_id=None,
                    target_type="purchase_approval",
                    target_id=approval_id,
                    metadata={"trigger": "sweeper"},
                )
        if len(flipped) < _SWEEP_BATCH:
            return


async def purge_idempotency_keys(ctx: Mapping[str, Any]) -> None:
    """Nightly cron. Stored responses hold `parent_note`, so they are not kept."""
    clock: Clock = ctx["clock"]
    session_factory: SessionFactory = ctx["session_factory"]
    while True:
        async with session_factory() as session, session.begin():
            deleted = await IdempotencyRepository(session).delete_older_than(
                clock.now() - _IDEMPOTENCY_RETENTION, _PURGE_BATCH
            )
        if deleted < _PURGE_BATCH:
            return


async def purge_erased_objects(ctx: Mapping[str, Any], *, user_id: str) -> None:
    """Right after erasure. Never marks the row: a presigned upload may still arrive."""
    storage: ObjectStorage = ctx["object_storage"]
    session_factory: SessionFactory = ctx["session_factory"]
    erased_id = UUID(user_id)
    async with session_factory() as session, session.begin():
        is_erased = await ErasureRepository(session).is_erased(erased_id)
    # A destructive job must not trust its Redis argument alone.
    if not is_erased:
        _logger.warning("job.skipped", user_id=user_id)
        return
    try:
        await _delete_user_objects(storage, erased_id)
    except (ObjectStorageError, TimeoutError) as exc:
        _retry_or_give_up(ctx, exc, JobName.PURGE_ERASED_OBJECTS, user_id=user_id)
    except DomainError as exc:
        _skip_unconfigured_storage(exc)


async def sweep_erased_objects(ctx: Mapping[str, Any]) -> None:
    """Nightly cron. Catches lost jobs and late presigned uploads; no transaction spans I/O."""
    storage: ObjectStorage = ctx["object_storage"]
    clock: Clock = ctx["clock"]
    session_factory: SessionFactory = ctx["session_factory"]
    started_at = clock.now()
    failures_in_a_row = 0
    while True:
        async with session_factory() as session, session.begin():
            batch = await ErasureRepository(session).unpurged_objects(started_at, _PURGE_BATCH)
        for erased_at, user_id in batch:
            # Committed before the storage call: a hanging user also goes to the back.
            async with session_factory() as session, session.begin():
                await ErasureRepository(session).record_purge_attempt(user_id, clock.now())
            try:
                await _delete_user_objects(storage, user_id)
            except (ObjectStorageError, TimeoutError) as exc:
                _logger.error(
                    "storage.sweep_failed", user_id=str(user_id), error=type(exc).__name__
                )
                failures_in_a_row += 1
                if failures_in_a_row >= _SWEEP_MAX_FAILURES:
                    return
                continue
            except DomainError as exc:
                _skip_unconfigured_storage(exc)
                return
            failures_in_a_row = 0
            now = clock.now()
            if erased_at <= now - _LATE_UPLOAD_WINDOW:
                async with session_factory() as session, session.begin():
                    await ErasureRepository(session).mark_objects_purged(user_id, now)
        if len(batch) < _PURGE_BATCH:
            return


async def purge_expired_tokens(ctx: Mapping[str, Any]) -> None:
    """Nightly cron. Token rows are not audit records; `audit_log` holds those."""
    clock: Clock = ctx["clock"]
    settings: Settings = ctx["settings"]
    session_factory: SessionFactory = ctx["session_factory"]
    consumed_before = clock.now() - timedelta(seconds=settings.refresh_grace_seconds)
    while True:
        async with session_factory() as session, session.begin():
            cleared = await RefreshTokenRepository(session).clear_stale_grace(
                consumed_before, _PURGE_BATCH
            )
        if cleared < _PURGE_BATCH:
            break
    cutoff = clock.now() - _TOKEN_RETENTION
    while True:
        async with session_factory() as session, session.begin():
            refresh = await RefreshTokenRepository(session).purge_expired(cutoff, _PURGE_BATCH)
            one_time = await OneTimeTokenRepository(session).delete_expired(cutoff, _PURGE_BATCH)
        # Blocked rows shrink `deleted`, so it cannot mean "done". A batch that deletes nothing
        # would be selected again, so it ends the run too.
        refresh_done = refresh.selected < _PURGE_BATCH or not refresh.deleted
        if refresh_done and one_time < _PURGE_BATCH:
            return


async def _delete_user_objects(storage: ObjectStorage, user_id: UUID) -> None:
    for prefix in user_object_prefixes(user_id):
        async with timeout(_STORAGE_TIMEOUT_SECONDS):
            await storage.delete_prefix(prefix)


def _skip_unconfigured_storage(exc: DomainError) -> None:
    """Without an adapter nothing was uploaded here; the rows stay open until one ships."""
    if exc.code is not ErrorCode.NOT_AVAILABLE:
        raise exc
    _logger.warning("storage.not_configured")


async def _send(
    ctx: Mapping[str, Any],
    ott_id: str,
    purpose: OneTimeTokenPurpose,
    template: EmailTemplate,
    job: JobName,
    path: str,
) -> None:
    settings: Settings = ctx["settings"]
    clock: Clock = ctx["clock"]
    sender: EmailSender = ctx["email_sender"]
    session_factory: SessionFactory = ctx["session_factory"]
    token_id = UUID(ott_id)
    recipient: str | None = None
    raw_token: str | None = None
    async with session_factory() as session, session.begin():
        row = await OneTimeTokenRepository(session).get_by_id(token_id)
        # Idempotency guard: only an open, unexpired token of the expected purpose gets mail.
        if (
            row is not None
            and row.purpose is purpose
            and row.used_at is None
            and row.expires_at > clock.now()
            and row.delivery_ciphertext is not None
        ):
            raw_token = decrypt_delivery(
                settings.delivery_encryption_key.get_secret_value(),
                row.delivery_ciphertext,
                row_id=token_id,
            )
            user = await UserRepository(session).get_by_id(row.user_id)
            if purpose is OneTimeTokenPurpose.EMAIL_CHANGE:
                recipient = (row.payload or {}).get("new_email")
            else:
                recipient = user.email if user is not None else None
    if recipient is None or raw_token is None:
        _logger.info("job.skipped", ott_id=ott_id)
        return
    link = f"{settings.frontend_base_url}/{path}?token={raw_token}"
    try:
        await sender.send(to=recipient, template=template, link=link)
    except EmailDeliveryError as exc:
        _retry_or_give_up(ctx, exc, job, ott_id=ott_id)
        return
    await _forget_token(session_factory, token_id)


async def _active_email(session: AsyncSession, user_id: UUID) -> str | None:
    user = await UserRepository(session).get_by_id(user_id)
    if user is None or user.status is not UserStatus.ACTIVE or is_synthetic_email(user.email):
        return None
    return user.email


async def _send_notice(
    ctx: Mapping[str, Any],
    recipient: str | None,
    template: EmailTemplate,
    job: JobName,
    path: str,
    subject_id: str,
) -> None:
    """Notices carry no secret: the link points at a signed-in page."""
    settings: Settings = ctx["settings"]
    sender: EmailSender = ctx["email_sender"]
    if recipient is None:
        _logger.info("job.skipped", subject_id=subject_id)
        return
    link = f"{settings.frontend_base_url}/{path}"
    try:
        await sender.send(to=recipient, template=template, link=link)
    except EmailDeliveryError as exc:
        _retry_or_give_up(ctx, exc, job, subject_id=subject_id)


def _retry_or_give_up(
    ctx: Mapping[str, Any], exc: Exception, job: JobName, **log_fields: str
) -> None:
    attempt = int(ctx.get("job_try", 1))
    if attempt >= _MAX_TRIES:
        _logger.error(
            "job.dead_letter",
            job=job.value,
            error=type(exc).__name__,
            attempts=attempt,
            **log_fields,
        )
        return
    raise Retry(defer=_BACKOFF_BASE_SECONDS**attempt) from exc


async def _forget_token(session_factory: SessionFactory, token_id: UUID) -> None:
    """The mail is out: drop the encrypted raw token so it is not retained."""
    async with session_factory() as session, session.begin():
        row = await OneTimeTokenRepository(session).get_by_id(token_id)
        if row is not None:
            row.delivery_ciphertext = None
