from datetime import date, datetime, timedelta
from uuid import UUID, uuid4, uuid7

from arq import Retry
from pytest import mark, raises
from pytest_mock import MockerFixture
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

from src.core.config import Settings
from src.core.errors import DomainError, ErrorCode
from src.core.ports import EmailTemplate, ObjectStorageError
from src.core.security import PasswordHasher, encrypt_delivery, hash_token
from src.db.session import SessionFactory
from src.integrations.stub_gateways import UnconfiguredObjectStorage
from src.jobs.identity_jobs import (
    expire_impersonation_sessions,
    expire_purchase_approvals,
    notify_child_decision,
    notify_parent_approval_request,
    notify_parent_share_link_blocked,
    purge_erased_objects,
    purge_erasure_ledger,
    purge_expired_tokens,
    purge_idempotency_keys,
    send_email_change,
    send_password_reset,
    send_trainer_invite,
    send_verification_email,
    send_welcome_email,
    sweep_erased_objects,
)
from src.models.approvals import IdempotencyKey, PurchaseApproval
from src.models.audit import AuditLog
from src.models.enums import ApprovalStatus, OneTimeTokenPurpose, UserStatus
from src.models.identity import ImpersonationSession, OneTimeToken, RefreshToken, UserErasure
from src.repositories.refresh_tokens import RefreshTokenRepository
from src.services.factory import ServiceBuilder
from tests.fakes.clock import FrozenClock
from tests.fakes.email import RecordingEmailSender, SentEmail
from tests.fakes.storage import InMemoryObjectStorage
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
                    objects_purged_at=clock.now(),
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
                    objects_purged_at=clock.now(),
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


@mark.parametrize(("is_charge_unconfirmed", "mails"), [(False, 0), (True, 1)])
async def test__notify_parent_approval_request__inactive_trainer_mails_only_unconfirmed_charge(
    db_session: AsyncSession,
    settings: Settings,
    clock: FrozenClock,
    hasher: PasswordHasher,
    session_factory_for_jobs: object,
    is_charge_unconfirmed: bool,
    mails: int,
) -> None:
    trainer = await create_trainer(db_session, hasher)
    parent = await create_user(db_session, hasher, email="parent@example.com")
    child = await create_player_profile(db_session, parent, is_dependent=True)
    approval = await create_approval(db_session, trainer, child, requested_at=clock.now())
    approval.charge_unconfirmed_at = clock.now() if is_charge_unconfirmed else None
    trainer.status = UserStatus.INACTIVE
    await db_session.commit()
    sender = RecordingEmailSender()
    expected = [
        SentEmail(
            "parent@example.com",
            EmailTemplate.APPROVAL_REQUEST,
            f"{settings.frontend_base_url}/approvals",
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
    profile = await create_player_profile(
        db_session, parent, is_dependent=True, login_user=child_user
    )
    profile_id = str(profile.id)
    sender = RecordingEmailSender()
    expected = [
        SentEmail(
            parent_email,
            EmailTemplate.SHARE_LINK_BLOCKED,
            f"{settings.frontend_base_url}/players",
        )
    ][:mails]

    await notify_parent_share_link_blocked(
        _ctx(session_factory_for_jobs, sender, settings, clock),
        player_profile_id=profile_id,
        share_link_id=str(uuid4()),
    )

    assert sender.sent == expected


async def test__notify_parent_share_link_blocked__inactive_profile_sends_nothing(
    db_session: AsyncSession,
    settings: Settings,
    clock: FrozenClock,
    hasher: PasswordHasher,
    session_factory_for_jobs: object,
) -> None:
    parent = await create_user(db_session, hasher, email="parent@example.com")
    profile = await create_player_profile(db_session, parent, is_dependent=True)
    profile_id = str(profile.id)
    # Deactivated after the job was queued, before it ran.
    async with db_session.begin():
        profile.is_active = False
    sender = RecordingEmailSender()

    await notify_parent_share_link_blocked(
        _ctx(session_factory_for_jobs, sender, settings, clock),
        player_profile_id=profile_id,
        share_link_id=str(uuid4()),
    )

    assert sender.sent == []


async def test__notify_parent_share_link_blocked__missing_profile_sends_nothing(
    settings: Settings, clock: FrozenClock, session_factory_for_jobs: object
) -> None:
    sender = RecordingEmailSender()

    await notify_parent_share_link_blocked(
        _ctx(session_factory_for_jobs, sender, settings, clock),
        player_profile_id=str(uuid4()),
        share_link_id=str(uuid4()),
    )

    assert sender.sent == []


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


async def test__purge_erased_objects__deletes_only_that_users_prefixes(
    db_session: AsyncSession,
    session_factory_for_jobs: SessionFactory,
    object_storage: InMemoryObjectStorage,
    clock: FrozenClock,
) -> None:
    user_id, other_id = uuid7(), uuid7()
    async with db_session.begin():
        db_session.add(_erasure_row(user_id, erased_at=clock.now()))
    for key in (
        f"avatars/{user_id}/a.png",
        f"logos/{user_id}/b.svg",
        f"uploads/logos/{user_id}/c.png",
        f"avatars/{other_id}/d.png",
    ):
        object_storage.put(key, b"x")
    ctx = {"object_storage": object_storage, "session_factory": session_factory_for_jobs}

    await purge_erased_objects(ctx, user_id=str(user_id))
    await purge_erased_objects(ctx, user_id=str(other_id))  # not erased: the guard skips it

    assert list(object_storage.objects) == [f"avatars/{other_id}/d.png"]


@mark.parametrize(("age_minutes", "is_marked"), [(59, False), (60, True)])
async def test__sweep_erased_objects__marks_only_after_late_uploads_are_impossible(
    db_session: AsyncSession,
    session_factory_for_jobs: SessionFactory,
    object_storage: InMemoryObjectStorage,
    clock: FrozenClock,
    age_minutes: int,
    is_marked: bool,
) -> None:
    user_id = uuid7()
    async with db_session.begin():
        erased_at = clock.now() - timedelta(minutes=age_minutes)
        db_session.add(_erasure_row(user_id, erased_at=erased_at))
    object_storage.put(f"avatars/{user_id}/a.png", b"x")

    await sweep_erased_objects(
        {
            "object_storage": object_storage,
            "session_factory": session_factory_for_jobs,
            "clock": clock,
        }
    )

    assert object_storage.objects == {}
    assert (await _purged_at(db_session, user_id) is not None) is is_marked


async def test__sweep_erased_objects__retries_a_failed_user_and_stops_in_an_outage(
    db_session: AsyncSession,
    session_factory_for_jobs: SessionFactory,
    object_storage: InMemoryObjectStorage,
    clock: FrozenClock,
    mocker: MockerFixture,
) -> None:
    user_ids = [uuid7() for _ in range(5)]
    async with db_session.begin():
        for user_id in user_ids:
            db_session.add(_erasure_row(user_id, erased_at=clock.now() - timedelta(days=30)))
    delete_prefix = mocker.patch.object(
        object_storage, "delete_prefix", side_effect=ObjectStorageError("down")
    )
    ctx = {
        "object_storage": object_storage,
        "session_factory": session_factory_for_jobs,
        "clock": clock,
    }

    await sweep_erased_objects(ctx)
    attempts = delete_prefix.await_count
    mocker.stopall()
    clock.advance(timedelta(days=1))  # the next nightly run
    await sweep_erased_objects(ctx)

    assert attempts == 3
    assert [await _purged_at(db_session, user_id) for user_id in user_ids] == [clock.now()] * 5


async def test__sweep_erased_objects__rows_that_always_fail_do_not_starve_newer_ones(
    db_session: AsyncSession,
    session_factory_for_jobs: SessionFactory,
    object_storage: InMemoryObjectStorage,
    clock: FrozenClock,
    mocker: MockerFixture,
) -> None:
    mocker.patch("src.jobs.identity_jobs._PURGE_BATCH", 2)
    locked_ids = [uuid7() for _ in range(3)]
    healthy_id = uuid7()
    async with db_session.begin():
        for age_days, user_id in zip((40, 39, 38, 30), (*locked_ids, healthy_id), strict=True):
            erased_at = clock.now() - timedelta(days=age_days)
            db_session.add(_erasure_row(user_id, erased_at=erased_at))
    delete_prefix = object_storage.delete_prefix

    async def refuse_locked(prefix: str) -> None:
        if any(str(user_id) in prefix for user_id in locked_ids):
            raise ObjectStorageError("retention lock")
        await delete_prefix(prefix)

    mocker.patch.object(object_storage, "delete_prefix", side_effect=refuse_locked)
    ctx = {
        "object_storage": object_storage,
        "session_factory": session_factory_for_jobs,
        "clock": clock,
    }

    await sweep_erased_objects(ctx)
    clock.advance(timedelta(days=1))
    await sweep_erased_objects(ctx)

    assert await _purged_at(db_session, healthy_id) == clock.now()
    assert [await _purged_at(db_session, user_id) for user_id in locked_ids] == [None] * 3


async def test__purge_erasure_ledger__keeps_a_row_whose_objects_were_never_purged(
    db_session: AsyncSession,
    clock: FrozenClock,
    settings: Settings,
    session_factory_for_jobs: SessionFactory,
) -> None:
    user_id = uuid7()
    row = _erasure_row(user_id, erased_at=clock.now())
    row.legal_retention_until = clock.now().date() - timedelta(days=1)
    async with db_session.begin():
        db_session.add(row)

    with capture_logs() as logs:
        await purge_erasure_ledger(
            _ctx(session_factory_for_jobs, RecordingEmailSender(), settings, clock)
        )

    assert await _purged_at(db_session, user_id) is None  # the row is still there
    assert logs == [{"event": "erasure_ledger.kept_unpurged", "count": 1, "log_level": "warning"}]


async def test__purge_erased_objects__dead_letter_names_the_job_and_the_error(
    db_session: AsyncSession,
    session_factory_for_jobs: SessionFactory,
    object_storage: InMemoryObjectStorage,
    clock: FrozenClock,
    mocker: MockerFixture,
) -> None:
    user_id = uuid7()
    async with db_session.begin():
        db_session.add(_erasure_row(user_id, erased_at=clock.now()))
    mocker.patch.object(object_storage, "delete_prefix", side_effect=ObjectStorageError("down"))
    ctx = {
        "object_storage": object_storage,
        "session_factory": session_factory_for_jobs,
        "job_try": 5,
    }

    with capture_logs() as logs:
        await purge_erased_objects(ctx, user_id=str(user_id))

    assert logs == [
        {
            "event": "job.dead_letter",
            "job": "purge_erased_objects",
            "error": "ObjectStorageError",
            "attempts": 5,
            "user_id": str(user_id),
            "log_level": "error",
        }
    ]


async def test__purge_erased_objects__unconfigured_store_is_not_retried(
    db_session: AsyncSession,
    session_factory_for_jobs: SessionFactory,
    clock: FrozenClock,
) -> None:
    user_id = uuid7()
    async with db_session.begin():
        db_session.add(_erasure_row(user_id, erased_at=clock.now() - timedelta(days=1)))
    ctx = {
        "object_storage": UnconfiguredObjectStorage(),
        "session_factory": session_factory_for_jobs,
        "clock": clock,
    }

    await purge_erased_objects(ctx, user_id=str(user_id))
    await sweep_erased_objects(ctx)

    assert await _purged_at(db_session, user_id) is None


async def test__object_purge_jobs__unexpected_storage_error_is_not_swallowed(
    db_session: AsyncSession,
    session_factory_for_jobs: SessionFactory,
    object_storage: InMemoryObjectStorage,
    clock: FrozenClock,
    mocker: MockerFixture,
) -> None:
    user_id = uuid7()
    async with db_session.begin():
        db_session.add(_erasure_row(user_id, erased_at=clock.now() - timedelta(days=1)))
    failure = DomainError(ErrorCode.RATE_LIMITED, "slow down")
    mocker.patch.object(object_storage, "delete_prefix", side_effect=failure)
    ctx = {
        "object_storage": object_storage,
        "session_factory": session_factory_for_jobs,
        "clock": clock,
    }

    with raises(DomainError) as from_purge:
        await purge_erased_objects(ctx, user_id=str(user_id))
    with raises(DomainError) as from_sweep:
        await sweep_erased_objects(ctx)

    assert (from_purge.value, from_sweep.value) == (failure, failure)
    assert await _purged_at(db_session, user_id) is None


async def test__purge_expired_tokens__drops_rows_past_retention_and_stale_grace(
    db_session: AsyncSession,
    hasher: PasswordHasher,
    session_factory_for_jobs: SessionFactory,
    clock: FrozenClock,
    settings: Settings,
) -> None:
    user = await create_user(db_session, hasher)
    now = clock.now()
    successor = _refresh_row(user.id, "new", expires_at=now - timedelta(days=8))
    old = _refresh_row(user.id, "old", expires_at=now - timedelta(days=9))
    kept = _refresh_row(user.id, "kept", expires_at=now + timedelta(days=1))
    kept.consumed_at = now - timedelta(minutes=1)
    kept.grace_ciphertext = b"blob"
    async with db_session.begin():
        db_session.add_all([successor, kept])
        await db_session.flush()
        old.successor_id = successor.id
        db_session.add(old)
        for name, age_days in (("gone", 8), ("open", 6)):
            db_session.add(
                OneTimeToken(
                    id=uuid7(),
                    user_id=user.id,
                    purpose=OneTimeTokenPurpose.EMAIL_VERIFY,
                    token_hash=hash_token(name),
                    expires_at=now - timedelta(days=age_days),
                )
            )

    await purge_expired_tokens(
        {"session_factory": session_factory_for_jobs, "clock": clock, "settings": settings}
    )

    refresh = await read(
        db_session,
        lambda s: s.execute(select(RefreshToken.token_hash, RefreshToken.grace_ciphertext)),
    )
    one_time = await read(db_session, lambda s: s.execute(select(OneTimeToken.token_hash)))
    assert refresh.all() == [(hash_token("kept"), None)]
    assert one_time.scalars().all() == [hash_token("open")]


async def test__purge_expired_tokens__clears_stale_grace_beyond_one_batch(
    db_session: AsyncSession,
    hasher: PasswordHasher,
    session_factory_for_jobs: SessionFactory,
    clock: FrozenClock,
    settings: Settings,
    mocker: MockerFixture,
) -> None:
    mocker.patch("src.jobs.identity_jobs._PURGE_BATCH", 2)
    user = await create_user(db_session, hasher)
    rows = [
        _refresh_row(user.id, f"live{number}", expires_at=clock.now() + timedelta(days=1))
        for number in range(5)
    ]
    for row in rows:
        row.consumed_at = clock.now() - timedelta(minutes=1)
        row.grace_ciphertext = b"blob"
    async with db_session.begin():
        db_session.add_all(rows)

    await purge_expired_tokens(
        {"session_factory": session_factory_for_jobs, "clock": clock, "settings": settings}
    )

    grace = await read(db_session, lambda s: s.execute(select(RefreshToken.grace_ciphertext)))
    assert grace.scalars().all() == [None] * 5


async def test__purge_expired_tokens__removes_one_time_tokens_beyond_one_batch(
    db_session: AsyncSession,
    hasher: PasswordHasher,
    session_factory_for_jobs: SessionFactory,
    clock: FrozenClock,
    settings: Settings,
    mocker: MockerFixture,
) -> None:
    mocker.patch("src.jobs.identity_jobs._PURGE_BATCH", 2)
    user = await create_user(db_session, hasher)
    async with db_session.begin():
        db_session.add_all(
            OneTimeToken(
                id=uuid7(),
                user_id=user.id,
                purpose=OneTimeTokenPurpose.EMAIL_VERIFY,
                token_hash=hash_token(f"gone{number}"),
                expires_at=clock.now() - timedelta(days=8),
            )
            for number in range(5)
        )

    await purge_expired_tokens(
        {"session_factory": session_factory_for_jobs, "clock": clock, "settings": settings}
    )

    one_time = await read(db_session, lambda s: s.execute(select(OneTimeToken.token_hash)))
    assert one_time.scalars().all() == []


async def test__purge_expired_tokens__removes_a_successor_whose_predecessor_is_kept(
    db_session: AsyncSession,
    hasher: PasswordHasher,
    clock: FrozenClock,
) -> None:
    user = await create_user(db_session, hasher)
    successor = _refresh_row(user.id, "new", expires_at=clock.now() - timedelta(days=9))
    predecessor = _refresh_row(user.id, "old", expires_at=clock.now() - timedelta(days=8))
    async with db_session.begin():
        db_session.add(successor)
        await db_session.flush()
        predecessor.successor_id = successor.id
        db_session.add(predecessor)

    # The batch limit separates the pair, as two batches of the job can.
    async with db_session.begin():
        batch = await RefreshTokenRepository(db_session).purge_expired(
            clock.now() - timedelta(days=8, hours=12), 1
        )

    rows = await read(
        db_session,
        lambda s: s.execute(select(RefreshToken.token_hash, RefreshToken.successor_id)),
    )
    assert batch.deleted == 1
    assert rows.all() == [(hash_token("old"), None)]


def _erasure_row(user_id: UUID, *, erased_at: datetime) -> UserErasure:
    return UserErasure(
        id=uuid7(),
        original_user_id=user_id,
        original_email_hash="0" * 64,
        erased_by=uuid7(),
        erased_at=erased_at,
        legal_retention_until=date(2033, 1, 1),
    )


def _refresh_row(user_id: UUID, name: str, *, expires_at: datetime) -> RefreshToken:
    return RefreshToken(
        id=uuid7(),
        user_id=user_id,
        family_id=uuid4(),
        token_hash=hash_token(name),
        expires_at=expires_at,
    )


async def _purged_at(session: AsyncSession, user_id: UUID) -> datetime | None:
    statement = select(UserErasure.objects_purged_at).where(UserErasure.original_user_id == user_id)
    return (await read(session, lambda s: s.execute(statement))).scalar_one()
