from datetime import timedelta
from uuid import UUID, uuid4

from pytest import mark, raises
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.errors import DomainError, ErrorCode
from src.core.security import PasswordHasher
from src.models.audit import AuditLog
from src.models.enums import Role, UserStatus
from src.models.identity import ImpersonationSession, RefreshToken
from src.repositories.audit import AuditRepository
from src.repositories.refresh_tokens import RefreshTokenRepository
from src.services.audit import AuditService
from src.services.factory import ServiceBuilder, ServiceDeps
from src.services.sessions import Rotated, SessionService
from tests.fakes.clock import FrozenClock
from tests.helpers import create_admin, create_user, make_ctx, read

pytestmark = mark.integration


async def test__sessions__impersonation_family_keeps_act_and_expiry_across_rotation(
    db_session: AsyncSession, hasher: PasswordHasher, clock: FrozenClock, service_deps: ServiceDeps
) -> None:
    admin = await create_admin(db_session, hasher)
    target = await create_user(db_session, hasher, email="player@example.com")
    sessions = _sessions(db_session, service_deps)
    cap = clock.now() + timedelta(minutes=60)

    async with db_session.begin():
        issued = await sessions.issue_pair(
            target, trainer_id=None, ctx=make_ctx(), act_user_id=admin.id, expires_at=cap
        )
        outcome = await sessions.rotate(issued.refresh_token, ctx=make_ctx(), guard=_allow)

    assert isinstance(outcome, Rotated)
    assert (outcome.act_user_id, outcome.expires_at) == (admin.id, cap)
    assert service_deps.codec.decode(issued.access_token).act == admin.id


async def test__impersonation_start__issues_scoped_tokens_and_records_session_and_audit(
    db_session: AsyncSession,
    hasher: PasswordHasher,
    clock: FrozenClock,
    builder: ServiceBuilder,
    service_deps: ServiceDeps,
) -> None:
    admin = await create_admin(db_session, hasher)
    target = await create_user(db_session, hasher, email="player@example.com")

    started = await builder.impersonation().start(
        admin_id=admin.id, target_id=target.id, reason="support ticket", ctx=make_ctx()
    )

    claims = service_deps.codec.decode(started.tokens.access_token)
    assert (claims.user_id, claims.act, claims.role) == (target.id, admin.id, Role.PLAYER)
    assert started.expires_at == clock.now() + timedelta(minutes=60)
    assert started.target_user_id == target.id

    async def rows(
        session: AsyncSession,
    ) -> tuple[ImpersonationSession, list[str], list[UUID | None]]:
        stored = (await session.execute(select(ImpersonationSession))).scalar_one()
        actions = list((await session.execute(select(AuditLog.action))).scalars())
        acts = list((await session.execute(select(RefreshToken.act_user_id))).scalars())
        return stored, actions, acts

    stored, actions, acts = await read(db_session, rows)
    assert (stored.admin_user_id, stored.target_user_id, stored.family_id) == (
        admin.id,
        target.id,
        claims.family_id,
    )
    assert stored.reason == "support ticket"
    assert "impersonation.started" in actions
    assert acts == [admin.id]


async def test__impersonation_start__super_admin_target_is_forbidden_even_when_inactive(
    db_session: AsyncSession, hasher: PasswordHasher, builder: ServiceBuilder
) -> None:
    admin = await create_admin(db_session, hasher)
    other = await create_user(
        db_session,
        hasher,
        email="admin2@example.com",
        role=Role.SUPER_ADMIN,
        status=UserStatus.INACTIVE,
    )

    with raises(DomainError) as raised:
        await builder.impersonation().start(
            admin_id=admin.id, target_id=other.id, reason="support ticket", ctx=make_ctx()
        )

    assert raised.value.code is ErrorCode.CANNOT_IMPERSONATE_ADMIN


@mark.parametrize("status", [UserStatus.PENDING, UserStatus.INACTIVE, UserStatus.DELETED])
async def test__impersonation_start__non_active_target_is_rejected(
    status: UserStatus, db_session: AsyncSession, hasher: PasswordHasher, builder: ServiceBuilder
) -> None:
    admin = await create_admin(db_session, hasher)
    target = await create_user(db_session, hasher, email="t@example.com", status=status)

    with raises(DomainError) as raised:
        await builder.impersonation().start(
            admin_id=admin.id, target_id=target.id, reason="support ticket", ctx=make_ctx()
        )

    assert raised.value.code is ErrorCode.TARGET_NOT_ACTIVE


async def test__impersonation_start__unknown_target_is_not_found(
    db_session: AsyncSession, hasher: PasswordHasher, builder: ServiceBuilder
) -> None:
    admin = await create_admin(db_session, hasher)

    with raises(DomainError) as raised:
        await builder.impersonation().start(
            admin_id=admin.id, target_id=uuid4(), reason="support ticket", ctx=make_ctx()
        )

    assert raised.value.code is ErrorCode.NOT_FOUND


async def test__impersonation_exit__closes_session_revokes_family_and_second_exit_fails(
    db_session: AsyncSession,
    hasher: PasswordHasher,
    builder: ServiceBuilder,
    service_deps: ServiceDeps,
) -> None:
    admin = await create_admin(db_session, hasher)
    target = await create_user(db_session, hasher, email="player@example.com")
    started = await builder.impersonation().start(
        admin_id=admin.id, target_id=target.id, reason="support ticket", ctx=make_ctx()
    )
    family_id = service_deps.codec.decode(started.tokens.access_token).family_id

    await builder.impersonation().exit(family_id=family_id, ctx=make_ctx())

    async def state(session: AsyncSession) -> tuple[str | None, list[bool]]:
        stored = (await session.execute(select(ImpersonationSession))).scalar_one()
        revoked = [
            row.revoked_at is not None
            for row in (await session.execute(select(RefreshToken))).scalars()
        ]
        return stored.end_reason, revoked

    assert await read(db_session, state) == ("exit", [True])
    with raises(DomainError) as raised:
        await builder.impersonation().exit(family_id=family_id, ctx=make_ctx())
    assert raised.value.code is ErrorCode.IMPERSONATION_EXPIRED


def _sessions(session: AsyncSession, deps: ServiceDeps) -> SessionService:
    return SessionService(
        tokens=RefreshTokenRepository(session),
        audit=AuditService(AuditRepository(session), deps.clock),
        codec=deps.codec,
        clock=deps.clock,
        refresh_ttl=deps.settings.refresh_ttl,
        grace=timedelta(seconds=deps.settings.refresh_grace_seconds),
    )


async def _allow(_token: object) -> bool:
    return True
