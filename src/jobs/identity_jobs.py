from collections.abc import Mapping
from typing import Any
from uuid import UUID

from arq import Retry
from structlog import get_logger

from src.core.config import Settings
from src.core.ports import Clock, EmailDeliveryError, EmailSender, EmailTemplate
from src.core.security import decrypt_delivery
from src.db.session import SessionFactory
from src.models.enums import OneTimeTokenPurpose
from src.repositories.one_time_tokens import OneTimeTokenRepository
from src.repositories.users import UserRepository

_logger = get_logger(__name__)
_MAX_TRIES = 5
_BACKOFF_BASE_SECONDS = 2


async def send_password_reset(ctx: Mapping[str, Any], *, ott_id: str) -> None:
    await _send(
        ctx,
        ott_id,
        OneTimeTokenPurpose.PASSWORD_RESET,
        EmailTemplate.PASSWORD_RESET,
        "reset-password",
    )


async def send_verification_email(ctx: Mapping[str, Any], *, ott_id: str) -> None:
    await _send(
        ctx,
        ott_id,
        OneTimeTokenPurpose.EMAIL_VERIFY,
        EmailTemplate.EMAIL_VERIFICATION,
        "verify-email",
    )


async def send_trainer_invite(ctx: Mapping[str, Any], *, ott_id: str) -> None:
    await _send(
        ctx,
        ott_id,
        OneTimeTokenPurpose.TRAINER_SETUP,
        EmailTemplate.TRAINER_INVITE,
        "trainer-setup",
    )


async def _send(
    ctx: Mapping[str, Any],
    ott_id: str,
    purpose: OneTimeTokenPurpose,
    template: EmailTemplate,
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
            recipient = user.email if user is not None else None
    if recipient is None or raw_token is None:
        _logger.info("job.skipped", ott_id=ott_id)
        return
    link = f"{settings.frontend_base_url}/{path}?token={raw_token}"
    try:
        await sender.send(to=recipient, template=template, link=link)
    except EmailDeliveryError as exc:
        _retry_or_give_up(ctx, ott_id, exc)
        return
    await _forget_token(session_factory, token_id)


def _retry_or_give_up(ctx: Mapping[str, Any], ott_id: str, exc: EmailDeliveryError) -> None:
    attempt = int(ctx.get("job_try", 1))
    if attempt >= _MAX_TRIES:
        _logger.error("job.dead_letter", ott_id=ott_id, attempts=attempt)
        return
    raise Retry(defer=_BACKOFF_BASE_SECONDS**attempt) from exc


async def _forget_token(session_factory: SessionFactory, token_id: UUID) -> None:
    """The mail is out: drop the encrypted raw token so it is not retained."""
    async with session_factory() as session, session.begin():
        row = await OneTimeTokenRepository(session).get_by_id(token_id)
        if row is not None:
            row.delivery_ciphertext = None
