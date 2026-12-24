"""Parallel decisions on real committed transactions."""

from asyncio import gather
from dataclasses import dataclass
from uuid import UUID, uuid7

from pytest import fixture, mark
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from src.core.errors import DomainError, ErrorCode
from src.core.security import PasswordHasher
from src.services.approvals import ApprovalView, NewPurchase
from src.services.factory import ServiceBuilder, ServiceDeps
from tests.fakes.clock import FrozenClock
from tests.fakes.purchases import FakePurchaseGateway
from tests.fakes.queue import InMemoryJobQueue
from tests.helpers import create_player_profile, create_trainer, create_user, link_player

pytestmark = mark.integration


@dataclass(frozen=True)
class PendingApproval:
    parent_id: UUID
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
        parent = await create_user(session, hasher, email="parent@example.com")
        child = await create_user(session, hasher, email="child@example.com")
        profile = await create_player_profile(session, parent, is_dependent=True, login_user=child)
        await link_player(session, trainer, profile, linked_at=clock.now())
        builder = ServiceBuilder(session=session, queue=InMemoryJobQueue(), deps=service_deps)
        purchase = NewPurchase(
            trainer_id=trainer.id, subject_type="event", subject_id=uuid7(), amount_cents=100
        )
        view = await builder.approvals().request(child.id, purchase)
    assert view is not None
    return PendingApproval(parent.id, view.id)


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
