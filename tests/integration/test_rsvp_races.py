"""Direct booking and payment method removal on real committed transactions."""

from asyncio import gather, sleep
from dataclasses import dataclass, replace
from datetime import timedelta
from uuid import UUID

from pytest import MonkeyPatch, fixture, mark, raises
from sqlalchemy import Update, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from src.core.errors import DomainError, ErrorCode
from src.core.ports import PurchaseNotChargedError
from src.core.security import PasswordHasher
from src.models.audit import AuditLog
from src.models.commerce import PaymentMethod
from src.models.enums import LinkStatus
from src.models.profiles import PlayerProfile, TrainerPlayerLink
from src.repositories.payment_methods import PaymentMethodRepository
from src.services.approvals import ApprovalService, ApprovalView, NewPurchase
from src.services.factory import ServiceBuilder, ServiceDeps
from tests.fakes.clock import FrozenClock
from tests.fakes.purchases import FakePurchaseGateway
from tests.fakes.queue import InMemoryJobQueue
from tests.helpers import (
    audit_rows,
    create_event,
    create_player_profile,
    create_trainer,
    create_user,
    link_player,
)

pytestmark = mark.integration

_AFTER_LOOKUP_SECONDS = 0.05
_PROVIDER_TOKEN = "pm_abcdefgh12345678"


@dataclass(frozen=True)
class Booking:
    parent_id: UUID
    child_id: UUID
    player_id: UUID
    trainer_id: UUID
    event_id: UUID


@dataclass
class UnlinkingGateway(FakePurchaseGateway):
    """Tries to end every link from another connection while the purchase is running."""

    engine: AsyncEngine | None = None
    unlink_blocked: bool = False

    async def complete(self, **purchase: object) -> None:
        assert self.engine is not None
        try:
            async with self.engine.begin() as connection:
                await connection.execute(text("SET LOCAL lock_timeout = '200ms'"))
                await connection.execute(
                    update(TrainerPlayerLink).values(status=LinkStatus.INACTIVE)
                )
        except DBAPIError:
            self.unlink_blocked = True


@fixture
async def booking(
    migrated_engine: AsyncEngine,
    clean_committed_data: None,
    hasher: PasswordHasher,
    clock: FrozenClock,
) -> Booking:
    """A child who may spend tokens without approval, and a token-priced event."""
    async with AsyncSession(migrated_engine, expire_on_commit=False) as session:
        trainer = await create_trainer(session, hasher)
        parent = await create_user(session, hasher, email="parent@example.com", email_verified=True)
        child = await create_user(session, hasher, email="child@example.com")
        profile = await create_player_profile(session, parent, is_dependent=True, login_user=child)
        async with session.begin():
            profile.token_spend_requires_approval = False
        await link_player(session, trainer, profile, linked_at=clock.now())
        event = await create_event(
            session, trainer, starts_at=clock.now() + timedelta(days=1), token_price=3
        )
    return Booking(parent.id, child.id, profile.id, trainer.id, event.id)


@mark.parametrize(
    ("change", "code"),
    [
        (
            update(TrainerPlayerLink).values(status=LinkStatus.INACTIVE),
            ErrorCode.NOT_FOUND,
        ),
        (
            update(PlayerProfile).values(token_spend_requires_approval=True),
            ErrorCode.INVALID_STATE_TRANSITION,
        ),
    ],
    ids=["link_ended", "approval_turned_on"],
)
async def test__rsvp__change_after_the_approval_check_books_nothing(
    change: Update,
    code: ErrorCode,
    migrated_engine: AsyncEngine,
    booking: Booking,
    service_deps: ServiceDeps,
    purchases: FakePurchaseGateway,
    monkeypatch: MonkeyPatch,
) -> None:
    check = ApprovalService.request

    async def check_then_change(
        service: ApprovalService, child_user_id: UUID, purchase: NewPurchase
    ) -> ApprovalView | None:
        approval = await check(service, child_user_id, purchase)
        async with migrated_engine.begin() as connection:
            await connection.execute(change)
        return approval

    monkeypatch.setattr(ApprovalService, "request", check_then_change)

    with raises(DomainError) as refused:
        await _rsvp(migrated_engine, service_deps, booking)

    assert refused.value.code is code
    assert purchases.calls == []


async def test__rsvp__link_cannot_end_while_the_purchase_runs(
    migrated_engine: AsyncEngine, booking: Booking, service_deps: ServiceDeps
) -> None:
    gateway = UnlinkingGateway(engine=migrated_engine)

    await _rsvp(migrated_engine, replace(service_deps, purchases=gateway), booking)

    assert gateway.unlink_blocked


@mark.parametrize("failure", [ConnectionError("dropped"), TimeoutError(), ValueError("bad reply")])
async def test__rsvp__gateway_failure_is_not_available(
    failure: Exception,
    migrated_engine: AsyncEngine,
    booking: Booking,
    service_deps: ServiceDeps,
    purchases: FakePurchaseGateway,
) -> None:
    purchases.error = failure

    with raises(DomainError) as failed:
        await _rsvp(migrated_engine, service_deps, booking)

    assert failed.value.code is ErrorCode.NOT_AVAILABLE


@mark.parametrize(
    "refusal",
    [
        PurchaseNotChargedError(ErrorCode.INVALID_STATE_TRANSITION, "event is full"),
        DomainError(ErrorCode.INVALID_STATE_TRANSITION, "event is full"),
    ],
    ids=["not_charged", "domain_error"],
)
async def test__rsvp__gateway_refusal_reaches_the_caller_and_is_not_audited(
    refusal: DomainError,
    migrated_engine: AsyncEngine,
    booking: Booking,
    service_deps: ServiceDeps,
    purchases: FakePurchaseGateway,
) -> None:
    purchases.error = refusal

    with raises(DomainError) as refused:
        await _rsvp(migrated_engine, service_deps, booking)
    async with AsyncSession(migrated_engine) as session:
        booked = await audit_rows(session, "rsvp.booked")

    assert refused.value is refusal
    assert booked == []


async def test__payment_methods__parallel_removals_have_one_effect(
    migrated_engine: AsyncEngine,
    booking: Booking,
    service_deps: ServiceDeps,
    monkeypatch: MonkeyPatch,
) -> None:
    async with AsyncSession(migrated_engine, expire_on_commit=False) as session:
        builder = ServiceBuilder(session=session, queue=InMemoryJobQueue(), deps=service_deps)
        method, _ = await builder.payment_methods().add(booking.parent_id, _PROVIDER_TOKEN)
    get_active = PaymentMethodRepository.get_active

    async def get_active_then_pause(
        repository: PaymentMethodRepository, user_id: UUID, method_id: UUID
    ) -> PaymentMethod | None:
        found = await get_active(repository, user_id, method_id)
        await sleep(_AFTER_LOOKUP_SECONDS)  # without a lock, both callers would now see the row
        return found

    monkeypatch.setattr(PaymentMethodRepository, "get_active", get_active_then_pause)

    async def remove() -> ErrorCode | None:
        async with AsyncSession(migrated_engine, expire_on_commit=False) as session:
            builder = ServiceBuilder(session=session, queue=InMemoryJobQueue(), deps=service_deps)
            try:
                await builder.payment_methods().remove(booking.parent_id, method.id)
            except DomainError as exc:
                return exc.code
        return None

    results = await gather(remove(), remove())
    async with AsyncSession(migrated_engine) as session:
        rows = await session.scalars(
            select(AuditLog.id).where(AuditLog.action == "payment_method.removed")
        )

        assert len(rows.all()) == 1
    assert sorted(results, key=str) == sorted([None, ErrorCode.NOT_FOUND], key=str)


async def _rsvp(engine: AsyncEngine, deps: ServiceDeps, target: Booking) -> None:
    async with AsyncSession(engine, expire_on_commit=False) as session:
        builder = ServiceBuilder(session=session, queue=InMemoryJobQueue(), deps=deps)
        await builder.rsvps().request(target.child_id, target.trainer_id, target.event_id)
