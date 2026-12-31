from datetime import timedelta
from uuid import uuid4

from pytest import fixture, mark
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.context import RequestContext
from src.core.security import AccessTokenCodec, PasswordHasher, hash_token
from src.models.audit import AuditLog
from src.models.identity import RefreshToken, User
from src.repositories.audit import AuditRepository
from src.repositories.refresh_tokens import RefreshTokenRepository
from src.services.audit import AuditService
from src.services.sessions import (
    IssuedTokens,
    Replayed,
    Rotated,
    RotationInvalid,
    RotationReuse,
    SessionService,
)
from tests.fakes.clock import FrozenClock
from tests.helpers import create_trainer, create_user, read

pytestmark = mark.integration

_CTX = RequestContext(ip="203.0.113.7", ip_hash="iph", ua_hash="uah", request_id="req-12345678")
_GRACE = timedelta(seconds=5)


@fixture
def hasher() -> PasswordHasher:
    return PasswordHasher(time_cost=1, memory_cost_kib=8, parallelism=1)


@fixture
def codec(clock: FrozenClock) -> AccessTokenCodec:
    return AccessTokenCodec(signing_key="k" * 32, kid="k1", ttl=timedelta(minutes=15), clock=clock)


@fixture
def sessions(
    db_session: AsyncSession, clock: FrozenClock, codec: AccessTokenCodec
) -> SessionService:
    tokens = RefreshTokenRepository(db_session)
    return SessionService(
        tokens=tokens,
        audit=AuditService(AuditRepository(db_session), clock),
        codec=codec,
        clock=clock,
        refresh_ttl=timedelta(days=30),
        grace=_GRACE,
    )


async def _issue(
    db_session: AsyncSession, sessions: SessionService, hasher: PasswordHasher
) -> tuple[User, IssuedTokens]:
    user = await create_user(db_session, hasher)
    async with db_session.begin():
        issued = await sessions.issue_pair(user, trainer_id=None, ctx=_CTX)
    return user, issued


async def _allow(_: object) -> bool:
    return True


async def _deny(_: object) -> bool:
    return False


async def test__sessions__rotation_consumes_token_and_issues_successor_in_same_family(
    db_session: AsyncSession,
    sessions: SessionService,
    hasher: PasswordHasher,
    codec: AccessTokenCodec,
) -> None:
    user, issued = await _issue(db_session, sessions, hasher)

    async with db_session.begin():
        outcome = await sessions.rotate(issued.refresh_token, ctx=_CTX, guard=_allow)

    assert isinstance(outcome, Rotated)
    assert outcome.refresh_token != issued.refresh_token
    assert codec.decode(issued.access_token).family_id == outcome.family_id
    old = await read(
        db_session,
        lambda s: RefreshTokenRepository(s).get_by_hash(hash_token(issued.refresh_token)),
    )
    assert old is not None and old.consumed_at is not None and old.grace_ciphertext is not None


async def test__sessions__retry_inside_grace_returns_same_successor(
    db_session: AsyncSession, sessions: SessionService, hasher: PasswordHasher, clock: FrozenClock
) -> None:
    _, issued = await _issue(db_session, sessions, hasher)
    async with db_session.begin():
        first = await sessions.rotate(issued.refresh_token, ctx=_CTX, guard=_allow)
    clock.advance(_GRACE)  # boundary: exactly 5 s is still inside the window

    async with db_session.begin():
        retry = await sessions.rotate(issued.refresh_token, ctx=_CTX, guard=_allow)

    assert isinstance(first, Rotated) and isinstance(retry, Replayed)
    assert retry.refresh_token == first.refresh_token


async def test__sessions__reuse_after_grace_revokes_family_and_audits(
    db_session: AsyncSession, sessions: SessionService, hasher: PasswordHasher, clock: FrozenClock
) -> None:
    user, issued = await _issue(db_session, sessions, hasher)
    async with db_session.begin():
        first = await sessions.rotate(issued.refresh_token, ctx=_CTX, guard=_allow)
    assert isinstance(first, Rotated)
    clock.advance(_GRACE + timedelta(seconds=1))

    async with db_session.begin():
        reuse = await sessions.rotate(issued.refresh_token, ctx=_CTX, guard=_allow)
    async with db_session.begin():
        after = await sessions.rotate(first.refresh_token, ctx=_CTX, guard=_allow)

    assert isinstance(reuse, RotationReuse) and reuse.user_id == user.id
    assert isinstance(after, RotationInvalid)  # successor was revoked with the family


async def test__sessions__replay_is_refused_once_successor_was_consumed(
    db_session: AsyncSession, sessions: SessionService, hasher: PasswordHasher
) -> None:
    _, issued = await _issue(db_session, sessions, hasher)
    async with db_session.begin():
        first = await sessions.rotate(issued.refresh_token, ctx=_CTX, guard=_allow)
    assert isinstance(first, Rotated)
    async with db_session.begin():
        await sessions.rotate(first.refresh_token, ctx=_CTX, guard=_allow)  # successor used

    async with db_session.begin():
        replay = await sessions.rotate(issued.refresh_token, ctx=_CTX, guard=_allow)

    assert isinstance(replay, RotationReuse)


async def test__sessions__unknown_expired_and_guarded_tokens_are_invalid(
    db_session: AsyncSession, sessions: SessionService, hasher: PasswordHasher, clock: FrozenClock
) -> None:
    _, issued = await _issue(db_session, sessions, hasher)

    async with db_session.begin():
        unknown = await sessions.rotate("x" * 43, ctx=_CTX, guard=_allow)
        guarded = await sessions.rotate(issued.refresh_token, ctx=_CTX, guard=_deny)
    clock.advance(timedelta(days=30))
    async with db_session.begin():
        expired = await sessions.rotate(issued.refresh_token, ctx=_CTX, guard=_allow)

    assert [type(unknown), type(guarded), type(expired)] == [RotationInvalid] * 3
    row = await read(
        db_session,
        lambda s: RefreshTokenRepository(s).get_by_hash(hash_token(issued.refresh_token)),
    )
    assert row is not None and row.consumed_at is None  # a denied guard must not consume the token


async def test__sessions__grace_replay_refused_by_guard_revokes_without_reuse_audit(
    db_session: AsyncSession, sessions: SessionService, hasher: PasswordHasher
) -> None:
    _, issued = await _issue(db_session, sessions, hasher)
    async with db_session.begin():
        first = await sessions.rotate(issued.refresh_token, ctx=_CTX, guard=_allow)
    assert isinstance(first, Rotated)

    async with db_session.begin():
        retry = await sessions.rotate(issued.refresh_token, ctx=_CTX, guard=_deny)
    async with db_session.begin():
        successor = await sessions.rotate(first.refresh_token, ctx=_CTX, guard=_allow)
    audit_rows = await read(db_session, lambda s: s.scalars(select(AuditLog)))

    assert isinstance(retry, RotationInvalid)
    assert isinstance(successor, RotationInvalid)  # family was revoked
    assert audit_rows.all() == []  # no false theft signal


async def test__sessions__switch_to_stores_new_tenant_on_successor(
    db_session: AsyncSession, sessions: SessionService, hasher: PasswordHasher
) -> None:
    _, issued = await _issue(db_session, sessions, hasher)
    target = (await create_trainer(db_session, hasher)).id

    async with db_session.begin():
        outcome = await sessions.rotate(
            issued.refresh_token, ctx=_CTX, guard=_allow, switch_to=target
        )

    assert isinstance(outcome, Rotated) and outcome.trainer_id == target
    successor = await read(
        db_session,
        lambda s: RefreshTokenRepository(s).get_by_hash(hash_token(outcome.refresh_token)),
    )
    assert successor is not None and successor.trainer_id == target


async def test__sessions__foreign_family_is_invalid_and_leaves_token_usable(
    db_session: AsyncSession, sessions: SessionService, hasher: PasswordHasher
) -> None:
    _, issued = await _issue(db_session, sessions, hasher)

    async with db_session.begin():
        outcome = await sessions.rotate(
            issued.refresh_token, ctx=_CTX, guard=_allow, family_id=uuid4()
        )

    row = await read(
        db_session,
        lambda s: RefreshTokenRepository(s).get_by_hash(hash_token(issued.refresh_token)),
    )
    assert isinstance(outcome, RotationInvalid)
    assert row is not None and row.consumed_at is None and row.revoked_at is None


async def test__sessions__replay_of_a_switch_reports_the_successor_tenant_and_guards_it(
    db_session: AsyncSession, sessions: SessionService, hasher: PasswordHasher
) -> None:
    _, issued = await _issue(db_session, sessions, hasher)
    target = (await create_trainer(db_session, hasher)).id
    seen: list[object] = []

    async def record(token: RefreshToken) -> bool:
        seen.append(token.trainer_id)
        return True

    async with db_session.begin():
        await sessions.rotate(issued.refresh_token, ctx=_CTX, guard=_allow, switch_to=target)
    async with db_session.begin():
        replay = await sessions.rotate(
            issued.refresh_token, ctx=_CTX, guard=record, switch_to=target
        )

    assert isinstance(replay, Replayed) and replay.trainer_id == target
    assert seen == [target]  # the guard judged the successor, not the consumed token
