"""RSVP, parent approval and dependent removal through the real local adapters."""

from asyncio import gather
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import timedelta
from uuid import UUID

from pytest import fixture, mark, raises
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from src.core.errors import DomainError, ErrorCode
from src.core.security import PasswordHasher
from src.db.session import create_session_factory
from src.integrations.local_commerce import LocalPurchaseGateway, LocalRsvpGateway
from src.models.commerce import Rsvp
from src.models.enums import ApprovalStatus, RsvpStatus
from src.services.approvals import ApprovalView
from src.services.factory import ServiceBuilder, ServiceDeps
from tests.fakes.clock import FrozenClock
from tests.fakes.queue import InMemoryJobQueue
from tests.helpers import (
    create_event,
    create_player_profile,
    create_trainer,
    create_user,
    link_player,
)

pytestmark = mark.integration


@dataclass(frozen=True)
class Family:
    trainer_id: UUID
    parent_id: UUID
    child_id: UUID
    kid_id: UUID
    event_id: UUID


@fixture
async def family(
    migrated_engine: AsyncEngine,
    clean_committed_data: None,
    hasher: PasswordHasher,
    clock: FrozenClock,
) -> Family:
    async with AsyncSession(migrated_engine, expire_on_commit=False) as session:
        trainer = await create_trainer(session, hasher)
        parent = await create_user(session, hasher, email="parent@example.com", email_verified=True)
        child = await create_user(session, hasher, email="child@example.com")
        kid = await create_player_profile(session, parent, is_dependent=True, login_user=child)
        await link_player(session, trainer, kid, linked_at=clock.now())
        event = await create_event(session, trainer, starts_at=clock.now() + timedelta(days=1))
    return Family(trainer.id, parent.id, child.id, kid.id, event.id)


@fixture
def local_deps(
    service_deps: ServiceDeps, migrated_engine: AsyncEngine, clock: FrozenClock
) -> ServiceDeps:
    sessions = create_session_factory(migrated_engine)
    return replace(
        service_deps,
        purchases=LocalPurchaseGateway(sessions, clock),
        rsvp=LocalRsvpGateway(sessions, clock),
    )


async def test__rsvp_flow__approve_books_once_and_the_booking_blocks_removal(
    migrated_engine: AsyncEngine, family: Family, local_deps: ServiceDeps
) -> None:
    approval_id = await _request_rsvp(migrated_engine, local_deps, family)

    async with _builder(migrated_engine, local_deps) as builder:
        approved = await builder.approvals().approve(
            family.parent_id, approval_id, idempotency_key="key-1"
        )
    [booked] = await _rsvps(migrated_engine)
    async with _builder(migrated_engine, local_deps) as builder:
        with raises(DomainError) as blocked:
            await builder.players().delete(family.parent_id, family.kid_id)

    assert approved.status is ApprovalStatus.APPROVED
    assert (booked.status, booked.approval_id) == (RsvpStatus.CONFIRMED, approval_id)
    assert blocked.value.code is ErrorCode.ACTIVE_COMMITMENTS
    assert blocked.value.details == {"count": "1", "rsvp_ids": [str(booked.id)]}


async def test__rsvp_flow__ten_parallel_approves_book_one_seat(
    migrated_engine: AsyncEngine, family: Family, local_deps: ServiceDeps
) -> None:
    approval_id = await _request_rsvp(migrated_engine, local_deps, family)

    async def approve(number: int) -> ApprovalView | DomainError:
        async with _builder(migrated_engine, local_deps) as builder:
            try:
                return await builder.approvals().approve(
                    family.parent_id, approval_id, idempotency_key=f"key-{number}"
                )
            except DomainError as exc:
                return exc

    results = await gather(*(approve(number) for number in range(10)))

    assert sum(isinstance(item, ApprovalView) for item in results) == 1
    assert len(await _rsvps(migrated_engine)) == 1


@asynccontextmanager
async def _builder(engine: AsyncEngine, deps: ServiceDeps) -> AsyncIterator[ServiceBuilder]:
    async with AsyncSession(engine, expire_on_commit=False) as session:
        yield ServiceBuilder(session=session, queue=InMemoryJobQueue(), deps=deps)


async def _request_rsvp(engine: AsyncEngine, deps: ServiceDeps, family: Family) -> UUID:
    async with _builder(engine, deps) as builder:
        outcome = await builder.rsvps().request(family.child_id, family.trainer_id, family.event_id)
    assert outcome.approval is not None
    return outcome.approval.id


async def _rsvps(engine: AsyncEngine) -> list[Rsvp]:
    async with AsyncSession(engine) as session:
        return list((await session.execute(select(Rsvp))).scalars())
