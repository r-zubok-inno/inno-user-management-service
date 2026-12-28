"""Parallel decisions on real committed transactions."""

from asyncio import gather, sleep
from dataclasses import dataclass
from typing import Literal
from uuid import UUID, uuid7

from pytest import MonkeyPatch, fixture, mark
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from src.core.errors import DomainError, ErrorCode
from src.core.security import PasswordHasher
from src.models.approvals import PurchaseApproval
from src.models.enums import ApprovalStatus
from src.repositories.approvals import ApprovalRepository
from src.services.approvals import ApprovalView, NewPurchase
from src.services.factory import ServiceBuilder, ServiceDeps
from tests.fakes.clock import FrozenClock
from tests.fakes.purchases import FakePurchaseGateway
from tests.fakes.queue import InMemoryJobQueue
from tests.helpers import create_player_profile, create_trainer, create_user, link_player

pytestmark = mark.integration


_PARALLEL_CALLS = 10
_GATEWAY_SECONDS = 0.2  # keeps the winner's transaction open while the others arrive
_AFTER_LOOKUP_SECONDS = 0.05


@dataclass(frozen=True)
class PendingApproval:
    parent_id: UUID
    child_id: UUID
    trainer_id: UUID
    approval_id: UUID


@fixture
async def committed_approval(
    migrated_engine: AsyncEngine,
    clean_committed_data: None,
    hasher: PasswordHasher,
    clock: FrozenClock,
    service_deps: ServiceDeps,
) -> PendingApproval:
    async with AsyncSession(migrated_engine, expire_on_commit=False) as session:
        trainer = await create_trainer(session, hasher)
        parent = await create_user(session, hasher, email="parent@example.com", email_verified=True)
        child = await create_user(session, hasher, email="child@example.com")
        profile = await create_player_profile(session, parent, is_dependent=True, login_user=child)
        await link_player(session, trainer, profile, linked_at=clock.now())
        builder = ServiceBuilder(session=session, queue=InMemoryJobQueue(), deps=service_deps)
        purchase = NewPurchase(
            trainer_id=trainer.id, subject_type="event", subject_id=uuid7(), amount_cents=100
        )
        view = await builder.approvals().request(child.id, purchase)
    assert view is not None
    return PendingApproval(parent.id, child.id, trainer.id, view.id)


async def test__approve__ten_parallel_calls_have_one_effect(
    migrated_engine: AsyncEngine,
    committed_approval: PendingApproval,
    service_deps: ServiceDeps,
    purchases: FakePurchaseGateway,
) -> None:
    async def approve(number: int) -> ApprovalView | DomainError:
        async with AsyncSession(migrated_engine, expire_on_commit=False) as session:
            builder = ServiceBuilder(session=session, queue=InMemoryJobQueue(), deps=service_deps)
            try:
                return await builder.approvals().approve(
                    committed_approval.parent_id,
                    committed_approval.approval_id,
                    idempotency_key=f"key-{number}",
                )
            except DomainError as exc:
                return exc

    results = await gather(*(approve(number) for number in range(10)))

    assert sum(isinstance(item, ApprovalView) for item in results) == 1
    assert {item.code for item in results if isinstance(item, DomainError)} == {
        ErrorCode.APPROVAL_NOT_PENDING
    }
    assert purchases.calls == [committed_approval.approval_id]


async def test__approve__parallel_calls_with_one_key_all_get_the_same_answer(
    migrated_engine: AsyncEngine,
    committed_approval: PendingApproval,
    service_deps: ServiceDeps,
    purchases: FakePurchaseGateway,
) -> None:
    purchases.delay_seconds = _GATEWAY_SECONDS

    results = await gather(
        *(
            _decide(migrated_engine, service_deps, committed_approval, "approve")
            for _ in range(_PARALLEL_CALLS)
        )
    )

    assert isinstance(results[0], ApprovalView)
    assert results == [results[0]] * _PARALLEL_CALLS
    assert purchases.calls == [committed_approval.approval_id]


async def test__decide__parallel_approve_and_deny_with_one_key_have_one_winner(
    migrated_engine: AsyncEngine,
    committed_approval: PendingApproval,
    service_deps: ServiceDeps,
    purchases: FakePurchaseGateway,
) -> None:
    purchases.delay_seconds = _GATEWAY_SECONDS

    approved, denied = await gather(
        _decide(migrated_engine, service_deps, committed_approval, "approve"),
        _decide(migrated_engine, service_deps, committed_approval, "deny"),
    )

    winners = [item for item in (approved, denied) if isinstance(item, ApprovalView)]
    losers = [item.code for item in (approved, denied) if isinstance(item, DomainError)]
    assert len(winners) == 1
    assert losers == [ErrorCode.IDEMPOTENCY_KEY_REUSED]
    charged = [committed_approval.approval_id]
    assert purchases.calls == (charged if winners[0].status is ApprovalStatus.APPROVED else [])


async def test__approve__parallel_retries_with_one_key_recover_after_a_gateway_failure(
    migrated_engine: AsyncEngine,
    committed_approval: PendingApproval,
    service_deps: ServiceDeps,
    purchases: FakePurchaseGateway,
) -> None:
    purchases.delay_seconds = _GATEWAY_SECONDS
    purchases.error = DomainError(ErrorCode.NOT_AVAILABLE, "down")

    failed = await gather(
        *(_decide(migrated_engine, service_deps, committed_approval, "approve") for _ in range(2))
    )
    purchases.error = None
    recovered = await _decide(migrated_engine, service_deps, committed_approval, "approve")

    assert [item.code for item in failed if isinstance(item, DomainError)] == [
        ErrorCode.NOT_AVAILABLE
    ] * 2
    assert isinstance(recovered, ApprovalView)
    assert purchases.calls == [committed_approval.approval_id]


async def test__request__parallel_calls_for_one_subject_open_one_row(
    migrated_engine: AsyncEngine,
    committed_approval: PendingApproval,
    service_deps: ServiceDeps,
    monkeypatch: MonkeyPatch,
) -> None:
    find_pending = ApprovalRepository.find_pending

    async def find_pending_then_pause(
        repository: ApprovalRepository, player_id: UUID, subject_type: str, subject_id: UUID
    ) -> PurchaseApproval | None:
        found = await find_pending(repository, player_id, subject_type, subject_id)
        await sleep(_AFTER_LOOKUP_SECONDS)  # without a lock, every caller would now see no row
        return found

    monkeypatch.setattr(ApprovalRepository, "find_pending", find_pending_then_pause)
    queue = InMemoryJobQueue()
    purchase = NewPurchase(
        trainer_id=committed_approval.trainer_id,
        subject_type="event",
        subject_id=uuid7(),
        amount_cents=100,
    )

    async def request() -> ApprovalView | None:
        async with AsyncSession(migrated_engine, expire_on_commit=False) as session:
            builder = ServiceBuilder(session=session, queue=queue, deps=service_deps)
            return await builder.approvals().request(committed_approval.child_id, purchase)

    views = await gather(*(request() for _ in range(_PARALLEL_CALLS)))

    assert len({view.id for view in views if view is not None}) == 1
    assert None not in views
    assert len(queue.sent) == 1


async def _decide(
    engine: AsyncEngine,
    deps: ServiceDeps,
    target: PendingApproval,
    action: Literal["approve", "deny"],
) -> ApprovalView | DomainError:
    """One decision on its own connection, always with the same Idempotency-Key."""
    async with AsyncSession(engine, expire_on_commit=False) as session:
        service = ServiceBuilder(session=session, queue=InMemoryJobQueue(), deps=deps).approvals()
        try:
            if action == "approve":
                return await service.approve(
                    target.parent_id, target.approval_id, idempotency_key="same-key"
                )
            return await service.deny(
                target.parent_id,
                target.approval_id,
                parent_note=None,
                idempotency_key="same-key",
            )
        except DomainError as exc:
            return exc
