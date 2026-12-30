"""RSVP, parent approval and dependent removal through the real local adapters."""

from asyncio import gather
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import timedelta
from uuid import UUID

from pytest import fixture, mark, raises
from pytest_mock import MockerFixture
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from src.core.errors import DomainError, ErrorCode
from src.core.ports import RsvpGateway
from src.core.security import PasswordHasher
from src.db.session import create_session_factory
from src.integrations.local_commerce import LocalPurchaseGateway, LocalRsvpGateway
from src.models.approvals import PurchaseApproval
from src.models.commerce import Event, Rsvp
from src.models.enums import ApprovalStatus, LinkStatus, RsvpStatus, UserStatus
from src.models.identity import User
from src.models.profiles import PlayerProfile, TrainerPlayerLink
from src.repositories.idempotency import IdempotencyRepository
from src.services.approvals import ApprovalView
from src.services.audit import AuditService
from src.services.factory import ServiceBuilder, ServiceDeps
from tests.fakes.clock import FrozenClock
from tests.fakes.queue import InMemoryJobQueue
from tests.helpers import (
    audit_rows,
    create_event,
    create_player_profile,
    create_trainer,
    create_user,
    link_player,
    read,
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


async def test__rsvp_flow__repeat_of_an_approved_booking_is_refused(
    migrated_engine: AsyncEngine, family: Family, local_deps: ServiceDeps
) -> None:
    approval_id = await _request_rsvp(migrated_engine, local_deps, family)
    async with _builder(migrated_engine, local_deps) as builder:
        await builder.approvals().approve(family.parent_id, approval_id, idempotency_key="key-1")

    async with _builder(migrated_engine, local_deps) as builder:
        with raises(DomainError) as refused:
            await builder.rsvps().request(family.child_id, family.trainer_id, family.event_id)

    async with AsyncSession(migrated_engine) as session:
        approvals = list((await session.execute(select(PurchaseApproval.id))).scalars())
    assert (refused.value.code, refused.value.message) == (
        ErrorCode.INVALID_STATE_TRANSITION,
        "Already booked.",
    )
    assert approvals == [approval_id]
    assert len(await _rsvps(migrated_engine)) == 1


async def test__rsvp_flow__repeating_a_direct_booking_confirms_it_and_audits_once(
    migrated_engine: AsyncEngine, family: Family, local_deps: ServiceDeps
) -> None:
    await _allow_token_spend(migrated_engine, family)

    for _ in range(2):
        async with _builder(migrated_engine, local_deps) as builder:
            outcome = await builder.rsvps().request(
                family.child_id, family.trainer_id, family.event_id
            )
        assert outcome.approval is None

    async with AsyncSession(migrated_engine, expire_on_commit=False) as session:
        booked = await audit_rows(session, "rsvp.booked")
    assert len(await _rsvps(migrated_engine)) == 1
    assert [(row.actor_user_id, row.target_id) for row in booked] == [
        (family.child_id, family.event_id)
    ]


async def test__rsvp_flow__repeat_after_approval_is_turned_on_returns_the_booking(
    migrated_engine: AsyncEngine, family: Family, local_deps: ServiceDeps
) -> None:
    await _allow_token_spend(migrated_engine, family)
    async with _builder(migrated_engine, local_deps) as builder:
        await builder.rsvps().request(family.child_id, family.trainer_id, family.event_id)
    async with AsyncSession(migrated_engine) as session, session.begin():
        profile = await session.get_one(PlayerProfile, family.kid_id)
        profile.token_spend_requires_approval = True

    async with _builder(migrated_engine, local_deps) as builder:
        repeated = await builder.rsvps().request(
            family.child_id, family.trainer_id, family.event_id
        )

    async with AsyncSession(migrated_engine, expire_on_commit=False) as session:
        booked = await audit_rows(session, "rsvp.booked")
        approvals = list((await session.execute(select(PurchaseApproval))).scalars())
    assert repeated.approval is None
    assert approvals == []
    assert (len(await _rsvps(migrated_engine)), len(booked)) == (1, 1)


@mark.parametrize("inactive", ["parent", "trainer"])
async def test__rsvp_flow__direct_booking_is_refused_for_an_inactive_account(
    inactive: str,
    migrated_engine: AsyncEngine,
    family: Family,
    local_deps: ServiceDeps,
    clock: FrozenClock,
) -> None:
    """An adult books for themselves, so no approval step can refuse first."""
    async with AsyncSession(migrated_engine, expire_on_commit=False) as session:
        parent = await read(session, lambda inner: inner.get_one(User, family.parent_id))
        trainer = await read(session, lambda inner: inner.get_one(User, family.trainer_id))
        own = await create_player_profile(session, parent)
        await link_player(session, trainer, own, linked_at=clock.now())
    account_id = parent.id if inactive == "parent" else trainer.id
    async with AsyncSession(migrated_engine) as session, session.begin():
        account = await session.get_one(User, account_id)
        account.status = UserStatus.INACTIVE

    async with _builder(migrated_engine, local_deps) as builder:
        with raises(DomainError) as refused:
            await builder.rsvps().request(family.parent_id, family.trainer_id, family.event_id)

    assert refused.value.code is ErrorCode.NOT_FOUND
    assert await _rsvps(migrated_engine) == []


async def test__rsvp_flow__a_user_without_a_player_profile_is_not_found(
    migrated_engine: AsyncEngine, family: Family, local_deps: ServiceDeps
) -> None:
    async with _builder(migrated_engine, local_deps) as builder:
        with raises(DomainError) as refused:
            await builder.rsvps().request(family.trainer_id, family.trainer_id, family.event_id)

    assert refused.value.code is ErrorCode.NOT_FOUND
    assert await _rsvps(migrated_engine) == []


async def test__rsvp_flow__failed_approval_leaves_no_booking(
    migrated_engine: AsyncEngine,
    family: Family,
    local_deps: ServiceDeps,
    mocker: MockerFixture,
) -> None:
    approval_id = await _request_rsvp(migrated_engine, local_deps, family)
    mocker.patch.object(IdempotencyRepository, "complete", side_effect=RuntimeError("boom"))

    async with _builder(migrated_engine, local_deps) as builder:
        with raises(RuntimeError):
            await builder.approvals().approve(
                family.parent_id, approval_id, idempotency_key="key-1"
            )

    async with AsyncSession(migrated_engine) as session:
        status = (await session.execute(select(PurchaseApproval.status))).scalar_one()
    assert status is ApprovalStatus.PENDING
    assert await _rsvps(migrated_engine) == []


async def test__rsvp_flow__failed_direct_booking_leaves_no_booking(
    migrated_engine: AsyncEngine,
    family: Family,
    local_deps: ServiceDeps,
    mocker: MockerFixture,
) -> None:
    await _allow_token_spend(migrated_engine, family)
    mocker.patch.object(AuditService, "has_entry", side_effect=RuntimeError("boom"))

    async with _builder(migrated_engine, local_deps) as builder:
        with raises(RuntimeError):
            await builder.rsvps().request(family.child_id, family.trainer_id, family.event_id)

    assert await _rsvps(migrated_engine) == []


@mark.parametrize("path", ["parent_unlink", "parent_delete", "trainer_unlink"])
async def test__rsvp_flow__booking_made_after_the_first_check_blocks_the_unlink(
    path: str, migrated_engine: AsyncEngine, family: Family, local_deps: ServiceDeps
) -> None:
    approval_id = await _request_rsvp(migrated_engine, local_deps, family)

    async def book() -> None:
        async with _builder(migrated_engine, local_deps) as builder:
            await builder.approvals().approve(
                family.parent_id, approval_id, idempotency_key="key-1"
            )

    racing = replace(local_deps, rsvp=_BookAfterFirstCheck(local_deps.rsvp, book))

    async with _builder(migrated_engine, racing) as builder:
        with raises(DomainError) as blocked:
            if path == "parent_unlink":
                await builder.players().remove_trainer(
                    family.parent_id, family.kid_id, family.trainer_id
                )
            elif path == "parent_delete":
                await builder.players().delete(family.parent_id, family.kid_id)
            else:
                await builder.trainer_players().end_link(
                    trainer_id=family.trainer_id, player_profile_id=family.kid_id
                )

    async with AsyncSession(migrated_engine) as session:
        link_status = (await session.execute(select(TrainerPlayerLink.status))).scalar_one()
    assert blocked.value.code is ErrorCode.ACTIVE_COMMITMENTS
    assert link_status is LinkStatus.ACTIVE


@asynccontextmanager
async def _builder(engine: AsyncEngine, deps: ServiceDeps) -> AsyncIterator[ServiceBuilder]:
    async with AsyncSession(engine, expire_on_commit=False) as session:
        yield ServiceBuilder(session=session, queue=InMemoryJobQueue(), deps=deps)


async def _allow_token_spend(engine: AsyncEngine, family: Family) -> None:
    """The child may book without approval, and the event costs tokens."""
    async with AsyncSession(engine) as session, session.begin():
        profile = await session.get_one(PlayerProfile, family.kid_id)
        profile.token_spend_requires_approval = False
        event = await session.get_one(Event, family.event_id)
        event.price_cents, event.token_price = None, 3


async def _request_rsvp(engine: AsyncEngine, deps: ServiceDeps, family: Family) -> UUID:
    async with _builder(engine, deps) as builder:
        outcome = await builder.rsvps().request(family.child_id, family.trainer_id, family.event_id)
    assert outcome.approval is not None
    return outcome.approval.id


async def _rsvps(engine: AsyncEngine) -> list[Rsvp]:
    async with AsyncSession(engine) as session:
        return list((await session.execute(select(Rsvp))).scalars())


class _BookAfterFirstCheck:
    """Books right after the unlocked check answered "nothing blocks"."""

    def __init__(self, inner: RsvpGateway, book: Callable[[], Awaitable[None]]) -> None:
        self._inner = inner
        self._book = book
        self._is_booked = False

    async def future_paid_commitment_ids(
        self, *, player_profile_id: UUID, trainer_ids: Sequence[UUID]
    ) -> Sequence[UUID]:
        found = await self._inner.future_paid_commitment_ids(
            player_profile_id=player_profile_id, trainer_ids=trainer_ids
        )
        if not self._is_booked:
            self._is_booked = True
            await self._book()
        return found
