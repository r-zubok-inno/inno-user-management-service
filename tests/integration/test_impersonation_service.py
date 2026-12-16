from datetime import timedelta

from pytest import mark
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.security import PasswordHasher
from src.repositories.audit import AuditRepository
from src.repositories.refresh_tokens import RefreshTokenRepository
from src.services.audit import AuditService
from src.services.factory import ServiceDeps
from src.services.sessions import Rotated, SessionService
from tests.fakes.clock import FrozenClock
from tests.helpers import create_admin, create_user, make_ctx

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
