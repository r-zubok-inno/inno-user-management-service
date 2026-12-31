from datetime import timedelta
from uuid import UUID

from fakeredis import FakeAsyncRedis
from pytest import mark, raises
from pytest_mock import MockerFixture
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.config import Settings
from src.core.errors import DomainError, ErrorCode
from src.core.ports import JobName
from src.core.security import PasswordHasher
from src.models.audit import AuditLog
from src.models.enums import Role, UserStatus
from src.models.identity import OneTimeToken, User
from src.services.factory import ServiceBuilder
from src.services.principal_cache import PrincipalCache, PrincipalState
from tests.conftest import STRONG_PASSWORD
from tests.fakes.clock import FrozenClock
from tests.fakes.queue import InMemoryJobQueue
from tests.helpers import (
    create_player_profile,
    create_user,
    make_ctx,
    read,
    reveal_token,
    text_columns_containing,
)

pytestmark = mark.integration

_OLD = "old@example.com"
_NEW = "new@example.com"
_OTHER_PASSWORD = "another-strong-passphrase-77"
_LOGIN_LIMIT = 5


async def test__email_change__request_with_wrong_password_is_invalid_credentials(
    builder: ServiceBuilder,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    job_queue: InMemoryJobQueue,
) -> None:
    user = await create_user(db_session, hasher, email=_OLD)

    with raises(DomainError) as raised:
        await _request(builder, user, password="wrong-password-000")

    assert raised.value.code is ErrorCode.INVALID_CREDENTIALS
    assert job_queue.sent == []


async def test__email_change__request_stores_payload_and_queues_the_job(
    builder: ServiceBuilder,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    job_queue: InMemoryJobQueue,
) -> None:
    user = await create_user(db_session, hasher, email=_OLD)

    await _request(builder, user)

    async def payloads(session: AsyncSession) -> list[dict[str, str] | None]:
        return list((await session.execute(select(OneTimeToken.payload))).scalars())

    assert await read(db_session, payloads) == [{"new_email": _NEW}]
    assert [item.job for item in job_queue.sent] == [JobName.SEND_EMAIL_CHANGE]
    # The address is nowhere else: not in audit_log, not yet on the user.
    assert await text_columns_containing(db_session, _NEW) == ["one_time_tokens.payload"]


async def test__email_change__taken_address_is_accepted_and_fails_only_at_confirm(
    builder: ServiceBuilder,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    job_queue: InMemoryJobQueue,
    settings: Settings,
) -> None:
    user = await create_user(db_session, hasher, email=_OLD)
    await create_user(db_session, hasher, email=_NEW)
    await _request(builder, user)
    token = await reveal_token(db_session, settings, job_queue, JobName.SEND_EMAIL_CHANGE)

    with raises(DomainError) as raised:
        await builder.email_change().confirm(token, make_ctx())

    assert raised.value.code is ErrorCode.EMAIL_TAKEN


async def test__email_change__same_address_sends_nothing(
    builder: ServiceBuilder,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    job_queue: InMemoryJobQueue,
) -> None:
    user = await create_user(db_session, hasher, email=_OLD)

    await _request(builder, user, new_email=_OLD.upper())

    assert job_queue.sent == []


async def test__email_change__address_that_only_casefolds_equal_is_sent(
    builder: ServiceBuilder,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    job_queue: InMemoryJobQueue,
) -> None:
    user = await create_user(db_session, hasher, email="strasse@example.com")

    await _request(builder, user, new_email="straße@example.com")

    assert [item.job for item in job_queue.sent] == [JobName.SEND_EMAIL_CHANGE]


async def test__email_change__child_login_is_forbidden(
    builder: ServiceBuilder, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    parent = await create_user(db_session, hasher, email="parent@example.com")
    child = await create_user(db_session, hasher, email=_OLD)
    await create_player_profile(db_session, parent, is_dependent=True, login_user=child)

    with raises(DomainError) as raised:
        await _request(builder, child)

    assert raised.value.code is ErrorCode.CHILD_FORBIDDEN


async def test__email_change__fourth_request_in_an_hour_is_rate_limited(
    builder: ServiceBuilder, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    user = await create_user(db_session, hasher, email=_OLD)
    for _ in range(3):
        await _request(builder, user)

    with raises(DomainError) as raised:
        await _request(builder, user)

    assert raised.value.code is ErrorCode.RATE_LIMITED


@mark.parametrize("spoil", ["used", "expired"])
async def test__email_change__used_or_expired_token_is_token_invalid(
    spoil: str,
    builder: ServiceBuilder,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    job_queue: InMemoryJobQueue,
    settings: Settings,
    clock: FrozenClock,
) -> None:
    user = await create_user(db_session, hasher, email=_OLD)
    await _request(builder, user)
    token = await reveal_token(db_session, settings, job_queue, JobName.SEND_EMAIL_CHANGE)
    if spoil == "used":
        await builder.email_change().confirm(token, make_ctx())
    else:
        clock.advance(timedelta(hours=25))

    with raises(DomainError) as raised:
        await builder.email_change().confirm(token, make_ctx())

    assert raised.value.code is ErrorCode.TOKEN_INVALID


async def test__email_change__password_reset_token_is_token_invalid(
    builder: ServiceBuilder,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    job_queue: InMemoryJobQueue,
    settings: Settings,
) -> None:
    await create_user(db_session, hasher, email=_OLD)
    await builder.auth().request_password_reset(_OLD)
    token = await reveal_token(db_session, settings, job_queue, JobName.SEND_PASSWORD_RESET)

    with raises(DomainError) as raised:
        await builder.email_change().confirm(token, make_ctx())

    assert raised.value.code is ErrorCode.TOKEN_INVALID


async def test__password_reset_request__matches_the_address_as_the_database_does(
    builder: ServiceBuilder,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    job_queue: InMemoryJobQueue,
) -> None:
    # `casefold()` keeps the dot of U+0130, the database does not.
    await create_user(db_session, hasher, email="\u0130pek@example.com")

    await builder.auth().request_password_reset("ipek@example.com")

    assert [job.job for job in job_queue.sent] == [JobName.SEND_PASSWORD_RESET]


async def test__email_change__confirm_kills_reset_links_sent_to_the_old_address(
    builder: ServiceBuilder,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    job_queue: InMemoryJobQueue,
    settings: Settings,
) -> None:
    user = await create_user(db_session, hasher, email=_OLD)
    await builder.auth().request_password_reset(_OLD)
    reset = await reveal_token(db_session, settings, job_queue, JobName.SEND_PASSWORD_RESET)
    await _request(builder, user)
    token = await reveal_token(db_session, settings, job_queue, JobName.SEND_EMAIL_CHANGE)
    await builder.email_change().confirm(token, make_ctx())

    with raises(DomainError) as raised:
        await builder.auth().confirm_password_reset(reset, "another-strong-passphrase-77")

    assert raised.value.code is ErrorCode.TOKEN_INVALID


async def test__email_change__password_change_cancels_the_pending_change(
    builder: ServiceBuilder,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    job_queue: InMemoryJobQueue,
    settings: Settings,
) -> None:
    user = await create_user(db_session, hasher, email=_OLD)
    await _request(builder, user)
    token = await reveal_token(db_session, settings, job_queue, JobName.SEND_EMAIL_CHANGE)
    await builder.auth().change_password(
        user_id=user.id,
        family_id=user.id,  # any id: there are no sessions to keep
        current_password=STRONG_PASSWORD,
        new_password="another-strong-passphrase-77",
    )

    with raises(DomainError) as raised:
        await builder.email_change().confirm(token, make_ctx())

    assert raised.value.code is ErrorCode.TOKEN_INVALID


async def test__email_change__password_reset_cancels_the_pending_change(
    builder: ServiceBuilder,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    job_queue: InMemoryJobQueue,
    settings: Settings,
) -> None:
    """Otherwise whoever knew the old password could still take the account after a reset."""
    user = await create_user(db_session, hasher, email=_OLD)
    user_id = user.id  # the refused confirm rolls back and expires `user`
    await _request(builder, user)
    token = await reveal_token(db_session, settings, job_queue, JobName.SEND_EMAIL_CHANGE)
    await builder.auth().request_password_reset(_OLD)
    reset = await reveal_token(db_session, settings, job_queue, JobName.SEND_PASSWORD_RESET)
    await builder.auth().confirm_password_reset(reset, _OTHER_PASSWORD)

    with raises(DomainError) as raised:
        await builder.email_change().confirm(token, make_ctx())

    assert raised.value.code is ErrorCode.TOKEN_INVALID
    assert await _email_of(db_session, user_id) == _OLD


async def test__email_change__deactivated_user_cannot_confirm(
    builder: ServiceBuilder,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    job_queue: InMemoryJobQueue,
    settings: Settings,
) -> None:
    user = await create_user(db_session, hasher, email=_OLD)
    user_id = user.id  # the refused confirm rolls back and expires `user`
    await _request(builder, user)
    token = await reveal_token(db_session, settings, job_queue, JobName.SEND_EMAIL_CHANGE)
    await _deactivate(db_session, user)

    with raises(DomainError) as raised:
        await builder.email_change().confirm(token, make_ctx())

    assert raised.value.code is ErrorCode.TOKEN_INVALID
    assert await _email_of(db_session, user_id) == _OLD


async def test__email_change__deactivated_user_cannot_request(
    builder: ServiceBuilder,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    job_queue: InMemoryJobQueue,
) -> None:
    user = await create_user(db_session, hasher, email=_OLD, status=UserStatus.INACTIVE)

    with raises(DomainError) as raised:
        await _request(builder, user)

    assert raised.value.code is ErrorCode.UNAUTHENTICATED
    assert job_queue.sent == []


async def test__email_change__exhausted_wrong_password_limit_blocks_the_correct_password(
    builder: ServiceBuilder,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    job_queue: InMemoryJobQueue,
) -> None:
    user = await create_user(db_session, hasher, email=_OLD)
    for _ in range(_LOGIN_LIMIT):
        with raises(DomainError) as wrong:
            await _request(builder, user, password="wrong-password-000")
        assert wrong.value.code is ErrorCode.INVALID_CREDENTIALS

    with raises(DomainError) as raised:
        await _request(builder, user)

    assert raised.value.code is ErrorCode.RATE_LIMITED
    assert job_queue.sent == []


async def test__email_change__password_changed_during_verification_is_rejected(
    builder: ServiceBuilder,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    job_queue: InMemoryJobQueue,
    mocker: MockerFixture,
) -> None:
    user = await create_user(db_session, hasher, email=_OLD)
    new_hash = await hasher.hash(_OTHER_PASSWORD)

    async def verify_then_change(password_hash: str, password: str) -> bool:
        """Stands in for a concurrent password change that commits while Argon2 runs."""
        async with db_session.begin():
            await db_session.execute(
                update(User).where(User.id == user.id).values(password_hash=new_hash)
            )
        return True

    mocker.patch.object(hasher, "verify", side_effect=verify_then_change)

    with raises(DomainError) as raised:
        await _request(builder, user)

    assert raised.value.code is ErrorCode.INVALID_CREDENTIALS
    assert job_queue.sent == []


async def test__email_change__confirm_marks_verified_and_drops_the_cached_principal(
    builder: ServiceBuilder,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    job_queue: InMemoryJobQueue,
    settings: Settings,
    redis: FakeAsyncRedis,
) -> None:
    user = await create_user(db_session, hasher, email=_OLD)
    cache = PrincipalCache(redis, ttl_seconds=settings.principal_cache_ttl_seconds)
    stale = PrincipalState(Role.PLAYER, UserStatus.ACTIVE, False, False, True)
    assert await cache.set(user.id, None, stale, generation=0)
    await _request(builder, user)
    token = await reveal_token(db_session, settings, job_queue, JobName.SEND_EMAIL_CHANGE)

    await builder.email_change().confirm(token, make_ctx())

    async def verified(session: AsyncSession) -> bool:
        statement = select(User.is_email_verified).where(User.id == user.id)
        return (await session.execute(statement)).scalar_one()

    assert await read(db_session, verified) is True
    assert await cache.get(user.id, None) is None


async def test__email_change__confirm_kills_verification_links_sent_to_the_old_address(
    builder: ServiceBuilder,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    job_queue: InMemoryJobQueue,
    settings: Settings,
) -> None:
    user = await create_user(db_session, hasher, email=_OLD)
    await builder.auth().resend_verification(user.id)
    verify = await reveal_token(db_session, settings, job_queue, JobName.SEND_VERIFICATION_EMAIL)
    await _request(builder, user)
    token = await reveal_token(db_session, settings, job_queue, JobName.SEND_EMAIL_CHANGE)
    await builder.email_change().confirm(token, make_ctx())

    with raises(DomainError) as raised:
        await builder.auth().verify_email(verify)

    assert raised.value.code is ErrorCode.TOKEN_INVALID


async def test__email_change__request_and_confirm_are_audited(
    builder: ServiceBuilder,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    job_queue: InMemoryJobQueue,
    settings: Settings,
) -> None:
    user = await create_user(db_session, hasher, email=_OLD)
    await _request(builder, user)
    token = await reveal_token(db_session, settings, job_queue, JobName.SEND_EMAIL_CHANGE)

    await builder.email_change().confirm(token, make_ctx("req-00000002"))

    async def records(session: AsyncSession) -> list[tuple[object, ...]]:
        statement = select(
            AuditLog.action, AuditLog.actor_user_id, AuditLog.target_id, AuditLog.request_id
        ).where(AuditLog.action.like("user.email_%"))
        return [tuple(row) for row in await session.execute(statement.order_by(AuditLog.id))]

    assert await read(db_session, records) == [
        ("user.email_change_requested", user.id, user.id, "req-00000001"),
        ("user.email_changed", user.id, user.id, "req-00000002"),
    ]


async def _request(
    builder: ServiceBuilder,
    user: User,
    *,
    new_email: str = _NEW,
    password: str = STRONG_PASSWORD,
) -> None:
    await builder.email_change().request(
        user_id=user.id, new_email=new_email, current_password=password, ctx=make_ctx()
    )


async def _deactivate(session: AsyncSession, user: User) -> None:
    async with session.begin():
        await session.execute(
            update(User).where(User.id == user.id).values(status=UserStatus.INACTIVE)
        )


async def _email_of(session: AsyncSession, user_id: UUID) -> str:
    async def query(inner: AsyncSession) -> str:
        return (await inner.execute(select(User.email).where(User.id == user_id))).scalar_one()

    return await read(session, query)
