from datetime import timedelta
from uuid import UUID, uuid7

from arq import Retry
from pytest import mark, raises
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.config import Settings
from src.core.ports import EmailTemplate
from src.core.security import PasswordHasher, encrypt_delivery, hash_token
from src.db.session import SessionFactory
from src.jobs.identity_jobs import (
    send_password_reset,
    send_trainer_invite,
    send_verification_email,
)
from src.models.enums import OneTimeTokenPurpose
from src.models.identity import OneTimeToken
from tests.fakes.clock import FrozenClock
from tests.fakes.email import RecordingEmailSender
from tests.helpers import create_user, delivery_ciphertext_of

pytestmark = mark.integration


def _ctx(
    session_factory: object,
    email: RecordingEmailSender,
    settings: Settings,
    clock: FrozenClock,
    try_number: int = 1,
) -> dict[str, object]:
    return {
        "session_factory": session_factory,
        "email_sender": email,
        "settings": settings,
        "clock": clock,
        "job_try": try_number,
    }


async def _seed(
    db_session: AsyncSession,
    hasher: PasswordHasher,
    clock: FrozenClock,
    purpose: OneTimeTokenPurpose,
) -> tuple[str, str]:
    user = await create_user(db_session, hasher, email="player@example.com")
    ott_id = uuid7()
    async with db_session.begin():
        db_session.add(
            OneTimeToken(
                id=ott_id,
                user_id=user.id,
                purpose=purpose,
                token_hash=hash_token("raw-token"),
                delivery_ciphertext=encrypt_delivery("d" * 32, "raw-token", row_id=ott_id),
                expires_at=clock.now() + timedelta(hours=1),
            )
        )
    return str(ott_id), "player@example.com"


async def test__send_password_reset__sends_link_to_the_users_address(
    db_session: AsyncSession,
    settings: Settings,
    clock: FrozenClock,
    hasher: PasswordHasher,
    session_factory_for_jobs: object,
) -> None:
    ott_id, email = await _seed(db_session, hasher, clock, OneTimeTokenPurpose.PASSWORD_RESET)
    sender = RecordingEmailSender()

    await send_password_reset(
        _ctx(session_factory_for_jobs, sender, settings, clock), ott_id=ott_id
    )

    assert [(sent.to, sent.template, sent.link) for sent in sender.sent] == [
        (
            email,
            EmailTemplate.PASSWORD_RESET,
            "http://localhost:3000/reset-password?token=raw-token",
        )
    ]


async def test__send_verification_email__skips_used_or_expired_tokens(
    db_session: AsyncSession,
    settings: Settings,
    clock: FrozenClock,
    hasher: PasswordHasher,
    session_factory_for_jobs: object,
) -> None:
    ott_id, _ = await _seed(db_session, hasher, clock, OneTimeTokenPurpose.EMAIL_VERIFY)
    sender = RecordingEmailSender()
    clock.advance(timedelta(hours=2))

    await send_verification_email(
        _ctx(session_factory_for_jobs, sender, settings, clock), ott_id=ott_id
    )

    assert sender.sent == []


async def test__jobs__delivery_failure_retries_with_backoff_then_gives_up_quietly(
    db_session: AsyncSession,
    settings: Settings,
    clock: FrozenClock,
    hasher: PasswordHasher,
    session_factory_for_jobs: object,
) -> None:
    ott_id, _ = await _seed(db_session, hasher, clock, OneTimeTokenPurpose.PASSWORD_RESET)
    failing = RecordingEmailSender(fail_times=10)

    with raises(Retry):
        await send_password_reset(
            _ctx(session_factory_for_jobs, failing, settings, clock, try_number=1), ott_id=ott_id
        )
    await send_password_reset(
        _ctx(session_factory_for_jobs, failing, settings, clock, try_number=5), ott_id=ott_id
    )


async def test__send_password_reset__drops_ciphertext_after_successful_send(
    db_session: AsyncSession,
    settings: Settings,
    clock: FrozenClock,
    hasher: PasswordHasher,
    session_factory_for_jobs: SessionFactory,
) -> None:
    ott_id, _ = await _seed(db_session, hasher, clock, OneTimeTokenPurpose.PASSWORD_RESET)
    sender = RecordingEmailSender()

    await send_password_reset(
        _ctx(session_factory_for_jobs, sender, settings, clock), ott_id=ott_id
    )

    assert await delivery_ciphertext_of(db_session, UUID(ott_id)) is None


async def test__send_trainer_invite__sends_setup_link_to_the_trainer(
    db_session: AsyncSession,
    settings: Settings,
    clock: FrozenClock,
    hasher: PasswordHasher,
    session_factory_for_jobs: SessionFactory,
) -> None:
    ott_id, email = await _seed(db_session, hasher, clock, OneTimeTokenPurpose.TRAINER_SETUP)
    sender = RecordingEmailSender()

    await send_trainer_invite(
        _ctx(session_factory_for_jobs, sender, settings, clock), ott_id=ott_id
    )

    assert [(sent.to, sent.template) for sent in sender.sent] == [
        (email, EmailTemplate.TRAINER_INVITE)
    ]
    assert sender.sent[0].link == f"{settings.frontend_base_url}/trainer-setup?token=raw-token"
