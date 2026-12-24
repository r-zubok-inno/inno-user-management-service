from datetime import date, timedelta
from uuid import UUID, uuid7

from arq import Retry
from pytest import mark, raises
from pytest_mock import MockerFixture
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.config import Settings
from src.core.ports import EmailTemplate
from src.core.security import PasswordHasher, encrypt_delivery, hash_token
from src.db.session import SessionFactory
from src.jobs.identity_jobs import (
    expire_impersonation_sessions,
    expire_purchase_approvals,
    notify_child_decision,
    notify_parent_approval_request,
    notify_parent_share_link_blocked,
    purge_erasure_ledger,
    purge_idempotency_keys,
    send_email_change,
    send_password_reset,
    send_trainer_invite,
    send_verification_email,
    send_welcome_email,
)
from src.models.approvals import IdempotencyKey, PurchaseApproval
from src.models.audit import AuditLog
from src.models.enums import ApprovalStatus, OneTimeTokenPurpose, UserStatus
from src.models.identity import ImpersonationSession, OneTimeToken, RefreshToken, UserErasure
from src.services.factory import ServiceBuilder
from tests.fakes.clock import FrozenClock
from tests.fakes.email import RecordingEmailSender, SentEmail
from tests.helpers import (
    create_admin,
    create_approval,
    create_player_profile,
    create_trainer,
    create_user,
    delivery_ciphertext_of,
    make_ctx,
    read,
)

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


async def test__expire_impersonation_sessions__closes_due_sessions_revokes_family_and_audits(
    db_session: AsyncSession,
    hasher: PasswordHasher,
    clock: FrozenClock,
    settings: Settings,
    builder: ServiceBuilder,
    session_factory_for_jobs: object,
) -> None:
    admin = await create_admin(db_session, hasher)
    first = await create_user(db_session, hasher, email="a@example.com")
    second = await create_user(db_session, hasher, email="b@example.com")
    await builder.impersonation().start(
        admin_id=admin.id, target_id=first.id, reason="ticket one", ctx=make_ctx()
    )
    clock.advance(timedelta(minutes=30))
    await builder.impersonation().start(
        admin_id=admin.id, target_id=second.id, reason="ticket two", ctx=make_ctx()
    )
    clock.advance(timedelta(minutes=31))  # first is past 60 min, second is not

    await expire_impersonation_sessions(
        _ctx(session_factory_for_jobs, RecordingEmailSender(), settings, clock)
    )

    async def state(session: AsyncSession) -> tuple[dict[UUID, str | None], list[str]]:
        ended = {
            row.target_user_id: row.end_reason
            for row in (await session.execute(select(ImpersonationSession))).scalars()
        }
        revoked_users = [
            row.user_id
            for row in (
                await session.execute(
                    select(RefreshToken).where(RefreshToken.revoked_at.is_not(None))
                )
            ).scalars()
        ]
        actions = list((await session.execute(select(AuditLog.action))).scalars())
        return ended, [str(u) for u in revoked_users] + actions

    ended, rest = await read(db_session, state)
    assert ended == {first.id: "expired", second.id: None}
    assert str(first.id) in rest and str(second.id) not in rest
    assert rest.count("impersonation.expired") == 1


async def test__purge_erasure_ledger__deletes_only_rows_strictly_past_retention(
    db_session: AsyncSession,
    clock: FrozenClock,
    settings: Settings,
    session_factory_for_jobs: object,
) -> None:
    today = clock.now().date()
    boundary_rows = {
        "past": today - timedelta(days=1),
        "today": today,
        "future": today + timedelta(days=1),
    }
    async with db_session.begin():
        for retention_until in boundary_rows.values():
            db_session.add(
                UserErasure(
                    id=uuid7(),
                    original_user_id=uuid7(),
                    original_email_hash="h" * 64,
                    erased_by=uuid7(),
                    reason=None,
                    erased_at=clock.now(),
                    legal_retention_until=retention_until,
                )
            )

    await purge_erasure_ledger(
        _ctx(session_factory_for_jobs, RecordingEmailSender(), settings, clock)
    )

    async def remaining(session: AsyncSession) -> set[date]:
        rows = await session.execute(select(UserErasure.legal_retention_until))
        return set(rows.scalars())

    assert await read(db_session, remaining) == {boundary_rows["today"], boundary_rows["future"]}


async def test__purge_erasure_ledger__processes_more_rows_than_one_batch(
    db_session: AsyncSession,
    clock: FrozenClock,
    settings: Settings,
    session_factory_for_jobs: object,
    mocker: MockerFixture,
) -> None:
    mocker.patch("src.jobs.identity_jobs._PURGE_BATCH", 2)
    past = clock.now().date() - timedelta(days=1)
    async with db_session.begin():
        for _ in range(5):
            db_session.add(
                UserErasure(
                    id=uuid7(),
                    original_user_id=uuid7(),
                    original_email_hash="h" * 64,
                    erased_by=uuid7(),
                    reason=None,
                    erased_at=clock.now(),
                    legal_retention_until=past,
                )
            )

    await purge_erasure_ledger(
        _ctx(session_factory_for_jobs, RecordingEmailSender(), settings, clock)
    )

    async def count(session: AsyncSession) -> int:
        return len(list((await session.execute(select(UserErasure.id))).scalars()))

    assert await read(db_session, count) == 0


@mark.parametrize(
    ("status", "email", "expected_recipients"),
    [
        (UserStatus.ACTIVE, "player@example.com", ["player@example.com"]),
        (UserStatus.INACTIVE, "player@example.com", []),
        (UserStatus.ACTIVE, "child+1@users.invalid", []),
    ],
)
async def test__send_welcome_email__mails_only_an_active_user_with_a_mailbox(
    db_session: AsyncSession,
    settings: Settings,
    clock: FrozenClock,
    hasher: PasswordHasher,
    session_factory_for_jobs: object,
    status: UserStatus,
    email: str,
    expected_recipients: list[str],
) -> None:
    user = await create_user(db_session, hasher, email=email, status=status)
    sender = RecordingEmailSender()

    await send_welcome_email(
        _ctx(session_factory_for_jobs, sender, settings, clock), user_id=str(user.id)
    )

    assert [(mail.to, mail.template) for mail in sender.sent] == [
        (recipient, EmailTemplate.WELCOME) for recipient in expected_recipients
    ]


async def test__send_welcome_email__delivery_failure_is_retried(
    db_session: AsyncSession,
    settings: Settings,
    clock: FrozenClock,
    hasher: PasswordHasher,
    session_factory_for_jobs: object,
) -> None:
    user = await create_user(db_session, hasher)
    sender = RecordingEmailSender(fail_times=1)

    with raises(Retry):
        await send_welcome_email(
            _ctx(session_factory_for_jobs, sender, settings, clock), user_id=str(user.id)
        )


async def test__send_email_change__mails_the_new_address_not_the_current_one(
    db_session: AsyncSession,
    session_factory_for_jobs: SessionFactory,
    hasher: PasswordHasher,
    settings: Settings,
    clock: FrozenClock,
) -> None:
    ott_id, _ = await _seed(db_session, hasher, clock, OneTimeTokenPurpose.EMAIL_CHANGE)
    async with db_session.begin():
        row = await db_session.get(OneTimeToken, UUID(ott_id))
        assert row is not None
        row.payload = {"new_email": "new@example.com"}
    sender = RecordingEmailSender()

    await send_email_change(_ctx(session_factory_for_jobs, sender, settings, clock), ott_id=ott_id)

    assert [(mail.to, mail.template, mail.link) for mail in sender.sent] == [
        (
            "new@example.com",
            EmailTemplate.EMAIL_CHANGE,
            f"{settings.frontend_base_url}/confirm-email-change?token=raw-token",
        )
    ]


@mark.parametrize(("age_hours", "mails"), [(0, 1), (48, 0)])
async def test__notify_parent_approval_request__mails_only_while_pending(
    db_session: AsyncSession,
    settings: Settings,
    clock: FrozenClock,
    hasher: PasswordHasher,
    session_factory_for_jobs: object,
    age_hours: int,
    mails: int,
) -> None:
    trainer = await create_trainer(db_session, hasher)
    parent = await create_user(db_session, hasher, email="parent@example.com")
    child = await create_player_profile(db_session, parent, is_dependent=True)
    approval = await create_approval(
        db_session, trainer, child, requested_at=clock.now() - timedelta(hours=age_hours)
    )
    sender = RecordingEmailSender()
    expected = [
        SentEmail(
            parent.email, EmailTemplate.APPROVAL_REQUEST, f"{settings.frontend_base_url}/approvals"
        )
    ][:mails]

    await notify_parent_approval_request(
        _ctx(session_factory_for_jobs, sender, settings, clock), approval_id=str(approval.id)
    )

    assert sender.sent == expected


@mark.parametrize(
    ("child_email", "mails"),
    [("kid@example.com", 1), ("child+1@users.invalid", 0)],
)
async def test__notify_child_decision__mails_only_a_real_child_mailbox(
    db_session: AsyncSession,
    settings: Settings,
    clock: FrozenClock,
    hasher: PasswordHasher,
    session_factory_for_jobs: object,
    child_email: str,
    mails: int,
) -> None:
    trainer = await create_trainer(db_session, hasher)
    parent = await create_user(db_session, hasher, email="parent@example.com")
    child_user = await create_user(db_session, hasher, email=child_email)
    child = await create_player_profile(
        db_session, parent, is_dependent=True, login_user=child_user
    )
    approval = await create_approval(
        db_session, trainer, child, requested_at=clock.now(), status=ApprovalStatus.DENIED
    )
    sender = RecordingEmailSender()
    expected = [
        SentEmail(
            child_email, EmailTemplate.CHILD_DECISION, f"{settings.frontend_base_url}/approvals"
        )
    ][:mails]

    await notify_child_decision(
        _ctx(session_factory_for_jobs, sender, settings, clock), approval_id=str(approval.id)
    )

    assert sender.sent == expected


@mark.parametrize(
    ("parent_email", "mails"),
    [("parent@example.com", 1), ("child+2@users.invalid", 0)],
)
async def test__notify_parent_share_link_blocked__mails_only_the_parent(
    db_session: AsyncSession,
    settings: Settings,
    clock: FrozenClock,
    hasher: PasswordHasher,
    session_factory_for_jobs: object,
    parent_email: str,
    mails: int,
) -> None:
    parent = await create_user(db_session, hasher, email=parent_email)
    child_user = await create_user(db_session, hasher, email="kid@example.com")
    await create_player_profile(db_session, parent, is_dependent=True, login_user=child_user)
    sender = RecordingEmailSender()
    expected = [
        SentEmail(
            parent_email,
            EmailTemplate.SHARE_LINK_BLOCKED,
            f"{settings.frontend_base_url}/players",
        )
    ][:mails]

    await notify_parent_share_link_blocked(
        _ctx(session_factory_for_jobs, sender, settings, clock), child_user_id=str(child_user.id)
    )

    assert sender.sent == expected


async def test__expire_purchase_approvals__flips_due_rows_and_audits_once(
    db_session: AsyncSession,
    settings: Settings,
    clock: FrozenClock,
    hasher: PasswordHasher,
    session_factory_for_jobs: object,
) -> None:
    trainer = await create_trainer(db_session, hasher)
    parent = await create_user(db_session, hasher, email="parent@example.com")
    child = await create_player_profile(db_session, parent, is_dependent=True)
    due = await create_approval(
        db_session, trainer, child, requested_at=clock.now() - timedelta(hours=48)
    )
    fresh = await create_approval(db_session, trainer, child, requested_at=clock.now())
    ctx = _ctx(session_factory_for_jobs, RecordingEmailSender(), settings, clock)

    await expire_purchase_approvals(ctx)
    await expire_purchase_approvals(ctx)

    statuses = await read(
        db_session,
        lambda s: s.execute(select(PurchaseApproval.id, PurchaseApproval.status)),
    )
    audit = await read(
        db_session,
        lambda s: s.execute(
            select(AuditLog.target_id, AuditLog.metadata_).where(
                AuditLog.action == "approval.expired"
            )
        ),
    )
    assert dict(statuses.all()) == {
        due.id: ApprovalStatus.EXPIRED,
        fresh.id: ApprovalStatus.PENDING,
    }
    assert audit.all() == [(due.id, {"trigger": "sweeper"})]


async def test__purge_idempotency_keys__deletes_only_rows_older_than_a_day(
    db_session: AsyncSession,
    settings: Settings,
    clock: FrozenClock,
    hasher: PasswordHasher,
    session_factory_for_jobs: object,
) -> None:
    user = await create_user(db_session, hasher, email="parent@example.com")
    ages = {"old": timedelta(hours=24, seconds=1), "new": timedelta(hours=23)}
    async with db_session.begin():
        db_session.add_all(
            IdempotencyKey(
                principal_id=user.id,
                key=key,
                endpoint="POST /a",
                request_hash="h",
                created_at=clock.now() - age,
            )
            for key, age in ages.items()
        )

    await purge_idempotency_keys(
        _ctx(session_factory_for_jobs, RecordingEmailSender(), settings, clock)
    )

    left = await read(db_session, lambda s: s.scalars(select(IdempotencyKey.key)))
    assert list(left) == ["new"]
