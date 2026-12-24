from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID, uuid7

from pytest import MonkeyPatch, fixture, mark, raises
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.errors import DomainError, ErrorCode
from src.core.pagination import PageRequest
from src.core.ports import JobName
from src.core.security import PasswordHasher
from src.models.approvals import PurchaseApproval
from src.models.audit import AuditLog
from src.models.enums import ApprovalStatus, LinkStatus
from src.models.identity import User
from src.models.profiles import PlayerProfile, TrainerPlayerLink
from src.services.approvals import ApprovalView, NewPurchase
from src.services.factory import ServiceBuilder
from tests.fakes.clock import FrozenClock
from tests.fakes.purchases import FakePurchaseGateway
from tests.fakes.queue import InMemoryJobQueue
from tests.helpers import create_player_profile, create_trainer, create_user, link_player, read

pytestmark = mark.integration

_SUBJECT = uuid7()


@dataclass(frozen=True)
class Family:
    trainer: User
    parent: User
    child: User
    profile: PlayerProfile


@fixture
async def family(db_session: AsyncSession, hasher: PasswordHasher, clock: FrozenClock) -> Family:
    """Trainer, parent, child login and the child's active link."""
    trainer = await create_trainer(db_session, hasher)
    parent = await create_user(db_session, hasher, email="parent@example.com", email_verified=True)
    child = await create_user(db_session, hasher, email="child@example.com")
    profile = await create_player_profile(db_session, parent, is_dependent=True, login_user=child)
    await link_player(db_session, trainer, profile, linked_at=clock.now())
    return Family(trainer, parent, child, profile)


@fixture
async def pending(builder: ServiceBuilder, family: Family) -> ApprovalView:
    view = await builder.approvals().request(family.child.id, _purchase(family, amount_cents=2500))
    assert view is not None
    return view


async def test__request__money_creates_pending_row_and_mails_parent(
    builder: ServiceBuilder, family: Family, job_queue: InMemoryJobQueue, clock: FrozenClock
) -> None:
    view = await builder.approvals().request(family.child.id, _purchase(family, amount_cents=2500))

    assert view is not None
    assert (view.status, view.currency) == (ApprovalStatus.PENDING, "USD")
    assert view.expires_at == clock.now() + timedelta(hours=48)
    assert [item.job for item in job_queue.sent] == [JobName.NOTIFY_PARENT_APPROVAL_REQUEST]


@mark.parametrize(("flag", "needed"), [(True, True), (False, False)])
async def test__request__tokens_follow_the_child_flag(
    builder: ServiceBuilder, db_session: AsyncSession, family: Family, flag: bool, needed: bool
) -> None:
    async with db_session.begin():
        family.profile.token_spend_requires_approval = flag
        db_session.add(family.profile)

    view = await builder.approvals().request(family.child.id, _purchase(family, token_amount=3))

    assert (view is not None) is needed


async def test__request__repeat_returns_the_open_row(
    builder: ServiceBuilder, family: Family, job_queue: InMemoryJobQueue
) -> None:
    service = builder.approvals()

    first = await service.request(family.child.id, _purchase(family, amount_cents=100))
    second = await service.request(family.child.id, _purchase(family, amount_cents=100))

    assert first is not None and second is not None
    assert first.id == second.id
    assert len(job_queue.sent) == 1


async def test__request__not_a_child_login_is_not_found(
    builder: ServiceBuilder, family: Family
) -> None:
    with raises(DomainError) as refused:
        await builder.approvals().request(family.parent.id, _purchase(family, amount_cents=100))

    assert refused.value.code is ErrorCode.NOT_FOUND


async def test__request__inactive_link_is_not_found(
    builder: ServiceBuilder,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    clock: FrozenClock,
    family: Family,
) -> None:
    other = await create_trainer(db_session, hasher, email="other@example.com", slug="other")
    await link_player(
        db_session, other, family.profile, status=LinkStatus.INACTIVE, linked_at=clock.now()
    )
    purchase = NewPurchase(
        trainer_id=other.id, subject_type="event", subject_id=_SUBJECT, amount_cents=100
    )

    with raises(DomainError) as refused:
        await builder.approvals().request(family.child.id, purchase)

    assert refused.value.code is ErrorCode.NOT_FOUND


async def test__request__expired_open_row_is_replaced(
    builder: ServiceBuilder, db_session: AsyncSession, family: Family, clock: FrozenClock
) -> None:
    service = builder.approvals()
    first = await service.request(family.child.id, _purchase(family, amount_cents=100))
    clock.advance(timedelta(hours=48))

    second = await service.request(family.child.id, _purchase(family, amount_cents=100))

    assert first is not None and second is not None
    assert first.id != second.id
    old = await read(db_session, lambda s: s.get_one(PurchaseApproval, first.id))
    assert old.status is ApprovalStatus.EXPIRED


async def test__approve__calls_gateway_once_and_stamps_row(
    builder: ServiceBuilder,
    db_session: AsyncSession,
    family: Family,
    pending: ApprovalView,
    purchases: FakePurchaseGateway,
    clock: FrozenClock,
) -> None:
    view = await builder.approvals().approve(family.parent.id, pending.id, idempotency_key="k1")

    assert (view.status, view.responded_at) == (ApprovalStatus.APPROVED, clock.now())
    assert purchases.calls == [pending.id]
    assert await _audit_actions(db_session, pending.id) == ["approval.approved"]


async def test__approve__gateway_failure_leaves_row_pending_and_key_reusable(
    builder: ServiceBuilder,
    db_session: AsyncSession,
    family: Family,
    pending: ApprovalView,
    purchases: FakePurchaseGateway,
) -> None:
    parent_id = family.parent.id  # a rollback expires the fixture's objects
    purchases.error = DomainError(ErrorCode.NOT_AVAILABLE, "down")
    service = builder.approvals()

    with raises(DomainError) as failed:
        await service.approve(parent_id, pending.id, idempotency_key="k1")

    assert failed.value.code is ErrorCode.NOT_AVAILABLE
    assert await _status_of(db_session, pending.id) is ApprovalStatus.PENDING
    purchases.error = None
    view = await service.approve(parent_id, pending.id, idempotency_key="k1")
    assert view.status is ApprovalStatus.APPROVED


async def test__approve__gateway_timeout_is_not_available(
    builder: ServiceBuilder,
    family: Family,
    pending: ApprovalView,
    purchases: FakePurchaseGateway,
    monkeypatch: MonkeyPatch,
) -> None:
    monkeypatch.setattr("src.services.approvals._GATEWAY_TIMEOUT_SECONDS", 0.01)
    purchases.delay_seconds = 1.0

    with raises(DomainError) as failed:
        await builder.approvals().approve(family.parent.id, pending.id, idempotency_key="k1")

    assert failed.value.code is ErrorCode.NOT_AVAILABLE


async def test__approve__same_key_replays_without_second_call(
    builder: ServiceBuilder,
    family: Family,
    pending: ApprovalView,
    purchases: FakePurchaseGateway,
) -> None:
    service = builder.approvals()

    first = await service.approve(family.parent.id, pending.id, idempotency_key="k1")
    second = await service.approve(family.parent.id, pending.id, idempotency_key="k1")

    assert second == first
    assert purchases.calls == [pending.id]


@mark.parametrize("other_approval", [True, False])
async def test__decide__same_key_for_another_request_is_reused_error(
    builder: ServiceBuilder, family: Family, pending: ApprovalView, other_approval: bool
) -> None:
    service = builder.approvals()
    await service.approve(family.parent.id, pending.id, idempotency_key="k1")
    target = uuid7() if other_approval else pending.id

    with raises(DomainError) as refused:
        await service.deny(family.parent.id, target, parent_note="no", idempotency_key="k1")

    assert refused.value.code is ErrorCode.IDEMPOTENCY_KEY_REUSED


async def test__decide__other_parent_is_not_found(
    builder: ServiceBuilder,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    pending: ApprovalView,
) -> None:
    stranger = await create_user(db_session, hasher, email="stranger@example.com")

    with raises(DomainError) as refused:
        await builder.approvals().approve(stranger.id, pending.id, idempotency_key="k1")

    assert refused.value.code is ErrorCode.NOT_FOUND


async def test__decide__decided_row_is_not_pending(
    builder: ServiceBuilder, family: Family, pending: ApprovalView
) -> None:
    service = builder.approvals()
    await service.approve(family.parent.id, pending.id, idempotency_key="k1")

    with raises(DomainError) as refused:
        await service.approve(family.parent.id, pending.id, idempotency_key="k2")

    assert refused.value.code is ErrorCode.APPROVAL_NOT_PENDING


async def test__decide__at_expiry_boundary_commits_the_flip(
    builder: ServiceBuilder,
    db_session: AsyncSession,
    family: Family,
    pending: ApprovalView,
    clock: FrozenClock,
    purchases: FakePurchaseGateway,
) -> None:
    clock.advance(timedelta(hours=48))
    service = builder.approvals()

    for key in ("k1", "k2"):
        with raises(DomainError) as refused:
            await service.approve(family.parent.id, pending.id, idempotency_key=key)
        assert refused.value.code is ErrorCode.APPROVAL_NOT_PENDING

    assert await _status_of(db_session, pending.id) is ApprovalStatus.EXPIRED
    assert await _audit_actions(db_session, pending.id) == ["approval.expired"]
    assert purchases.calls == []


async def test__approve__ended_link_is_invalid_state_but_deny_works(
    builder: ServiceBuilder,
    db_session: AsyncSession,
    family: Family,
    pending: ApprovalView,
    purchases: FakePurchaseGateway,
) -> None:
    parent_id = family.parent.id  # a rollback expires the fixture's objects
    async with db_session.begin():
        link = (await db_session.execute(select(TrainerPlayerLink))).scalar_one()
        link.status = LinkStatus.INACTIVE
    service = builder.approvals()

    with raises(DomainError) as refused:
        await service.approve(parent_id, pending.id, idempotency_key="k1")
    denied = await service.deny(parent_id, pending.id, parent_note=None, idempotency_key="k2")

    assert refused.value.code is ErrorCode.INVALID_STATE_TRANSITION
    assert denied.status is ApprovalStatus.DENIED
    assert purchases.calls == []


async def test__deny__stores_note_and_mails_child(
    builder: ServiceBuilder,
    family: Family,
    pending: ApprovalView,
    job_queue: InMemoryJobQueue,
) -> None:
    view = await builder.approvals().deny(
        family.parent.id, pending.id, parent_note="Not this week", idempotency_key="k1"
    )

    assert (view.status, view.parent_note) == (ApprovalStatus.DENIED, "Not this week")
    assert job_queue.sent[-1].job is JobName.NOTIFY_CHILD_DECISION


async def test__list_approvals__shows_overdue_pending_rows_as_expired(
    builder: ServiceBuilder, family: Family, pending: ApprovalView, clock: FrozenClock
) -> None:
    clock.advance(timedelta(hours=48))
    service = builder.approvals()
    page = PageRequest(limit=10, after=None)

    open_rows, _ = await service.list_approvals(family.parent.id, ApprovalStatus.PENDING, page)
    expired, _ = await service.list_approvals(family.parent.id, ApprovalStatus.EXPIRED, page)

    assert open_rows == []
    assert [(view.id, view.status) for view in expired] == [(pending.id, ApprovalStatus.EXPIRED)]


async def _status_of(session: AsyncSession, approval_id: UUID) -> ApprovalStatus:
    row = await read(
        session,
        lambda s: s.get_one(PurchaseApproval, approval_id, populate_existing=True),
    )
    return row.status


async def _audit_actions(session: AsyncSession, approval_id: UUID) -> list[str]:
    statement = select(AuditLog.action).where(AuditLog.target_id == approval_id)
    result = await read(session, lambda s: s.scalars(statement))
    return list(result)


def _purchase(
    family: Family, *, amount_cents: int | None = None, token_amount: int | None = None
) -> NewPurchase:
    return NewPurchase(
        trainer_id=family.trainer.id,
        subject_type="event",
        subject_id=_SUBJECT,
        amount_cents=amount_cents,
        token_amount=token_amount,
    )
