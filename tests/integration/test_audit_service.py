from uuid import uuid4

from pytest import mark
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.context import RequestContext
from src.models.audit import AuditLog
from src.repositories.audit import AuditRepository
from src.services.audit import AuditService
from tests.fakes.clock import FrozenClock
from tests.helpers import read

pytestmark = mark.integration


async def test__audit_service__records_entry_with_clock_time_and_context(
    db_session: AsyncSession, clock: FrozenClock
) -> None:
    actor, target = uuid4(), uuid4()
    service = AuditService(AuditRepository(db_session), clock)
    ctx = RequestContext(
        ip="203.0.113.7", ip_hash="iphash", ua_hash=None, request_id="req-12345678"
    )

    async with db_session.begin():
        service.record(
            "refresh.reuse_detected",
            actor_user_id=actor,
            target_type="refresh_family",
            target_id=target,
            metadata={"family": "x"},
            ctx=ctx,
        )
    rows = await read(db_session, lambda s: s.scalars(select(AuditLog)))

    entry = rows.one()
    assert (
        entry.action,
        entry.actor_user_id,
        entry.target_id,
        entry.metadata_,
        entry.request_id,
        entry.ip_hash,
    ) == (
        "refresh.reuse_detected",
        actor,
        target,
        {"family": "x"},
        "req-12345678",
        "iphash",
    )
    assert entry.occurred_at == clock.now()
