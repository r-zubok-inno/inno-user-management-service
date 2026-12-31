from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from uuid import UUID, uuid7

from pytest import MonkeyPatch, fixture, mark, param, raises
from pytest_mock import MockerFixture
from sqlalchemy import select
from sqlalchemy.event import listen
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from src.core.errors import DomainError, ErrorCode
from src.core.pagination import PageRequest
from src.core.ports import JobName, PurchaseNotChargedError
from src.core.security import PasswordHasher
from src.models.approvals import PurchaseApproval
from src.models.audit import AuditLog
from src.models.enums import ApprovalStatus, LinkStatus, UserStatus
from src.models.identity import User
from src.models.profiles import PlayerProfile, TrainerPlayerLink
from src.repositories.approvals import ApprovalRepository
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


async def test__request__flag_off_with_an_open_row_never_allows_a_second_charge(
    builder: ServiceBuilder,
    db_session: AsyncSession,
    family: Family,
    purchases: FakePurchaseGateway,
) -> None:
    parent_id = family.parent.id  # a rollback expires the fixture's objects
    service = builder.approvals()
    opened = await service.request(family.child.id, _purchase(family, token_amount=3))
    assert opened is not None
    await _turn_token_approval_off(db_session, family)

    repeat = await service.request(family.child.id, _purchase(family, token_amount=3))
    with suppress(DomainError):
        await service.approve(parent_id, opened.id, idempotency_key="k1")

    # None tells the caller to charge; the gateway must then not charge the old row too.
    charges = int(repeat is None) + len(purchases.calls)
    assert charges <= 1


@mark.parametrize("broken", ["ended_link", "never_linked", "inactive_trainer"])
async def test__request__flag_off_for_an_unlinked_trainer_is_not_found(
    builder: ServiceBuilder,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    family: Family,
    broken: str,
) -> None:
    child_id = family.child.id
    trainer_id = family.trainer.id
    await _turn_token_approval_off(db_session, family)
    if broken == "never_linked":
        other = await create_trainer(db_session, hasher, email="other@example.com", slug="other")
        trainer_id = other.id
    else:
        async with db_session.begin():
            if broken == "ended_link":
                link = (await db_session.execute(select(TrainerPlayerLink))).scalar_one()
                link.status = LinkStatus.INACTIVE
            else:
                trainer = await db_session.get_one(User, trainer_id)
                trainer.status = UserStatus.INACTIVE
    purchase = NewPurchase(
        trainer_id=trainer_id, subject_type="event", subject_id=_SUBJECT, token_amount=3
    )
    refused: ErrorCode | None = None

    try:
        await builder.approvals().request(child_id, purchase)
    except DomainError as exc:
        refused = exc.code

    assert refused is ErrorCode.NOT_FOUND


@mark.parametrize("closing", ["deny", "expiry"])
async def test__approve__timeout_after_charge_never_closes_the_row_as_unpaid(
    builder: ServiceBuilder,
    db_session: AsyncSession,
    family: Family,
    pending: ApprovalView,
    purchases: FakePurchaseGateway,
    clock: FrozenClock,
    monkeypatch: MonkeyPatch,
    closing: str,
) -> None:
    parent_id = family.parent.id  # a rollback expires the fixture's objects
    monkeypatch.setattr("src.services.approvals._GATEWAY_TIMEOUT_SECONDS", 0.05)
    purchases.delay_after_call_seconds = 1.0
    service = builder.approvals()
    with raises(DomainError) as failed:
        await service.approve(parent_id, pending.id, idempotency_key="k1")
    # A different code or no recorded charge means the scenario itself is broken.
    if failed.value.code is not ErrorCode.NOT_AVAILABLE or purchases.calls != [pending.id]:
        raise RuntimeError("the gateway did not charge and then time out")

    with suppress(DomainError):
        if closing == "deny":
            await service.deny(parent_id, pending.id, parent_note=None, idempotency_key="k2")
        else:
            clock.advance(timedelta(hours=48))
            await service.approve(parent_id, pending.id, idempotency_key="k2")

    unpaid = {ApprovalStatus.DENIED, ApprovalStatus.EXPIRED}
    assert await _status_of(db_session, pending.id) not in unpaid


async def test__approve__unconfirmed_charge_stays_open_until_a_retry_confirms_it(
    builder: ServiceBuilder,
    db_session: AsyncSession,
    family: Family,
    pending: ApprovalView,
    purchases: FakePurchaseGateway,
    clock: FrozenClock,
    monkeypatch: MonkeyPatch,
) -> None:
    parent_id = family.parent.id
    child_id = family.child.id
    purchase = _purchase(family, amount_cents=pending.amount_cents)
    monkeypatch.setattr("src.services.approvals._GATEWAY_TIMEOUT_SECONDS", 0.05)
    purchases.delay_after_call_seconds = 1.0
    service = builder.approvals()
    page = PageRequest(limit=10, after=None)
    with raises(DomainError):
        await service.approve(parent_id, pending.id, idempotency_key="k1")
    clock.advance(timedelta(hours=48))

    async with db_session.begin():
        swept = await ApprovalRepository(db_session).expire_due(clock.now(), 10)
    open_rows, _ = await service.list_approvals(parent_id, ApprovalStatus.PENDING, page)
    expired_rows, _ = await service.list_approvals(parent_id, ApprovalStatus.EXPIRED, page)
    repeat = await service.request(child_id, purchase)
    purchases.delay_after_call_seconds = 0.0
    confirmed = await service.approve(parent_id, pending.id, idempotency_key="k1")

    assert swept == []
    assert [view.id for view in open_rows] == [pending.id]
    assert expired_rows == []
    assert repeat is not None and repeat.id == pending.id
    assert confirmed.status is ApprovalStatus.APPROVED
    assert "approval.charge_unconfirmed" in await _audit_actions(db_session, pending.id)


@mark.parametrize(
    "failure",
    [DomainError(ErrorCode.NOT_AVAILABLE, "read timeout"), ConnectionError("dropped")],
)
async def test__deny__after_a_charge_records_the_row_as_approved(
    builder: ServiceBuilder,
    db_session: AsyncSession,
    family: Family,
    pending: ApprovalView,
    purchases: FakePurchaseGateway,
    failure: Exception,
    job_queue: InMemoryJobQueue,
) -> None:
    parent_id = family.parent.id
    purchases.error_after_call = failure
    service = builder.approvals()
    with raises(DomainError) as failed:
        await service.approve(parent_id, pending.id, idempotency_key="k1")

    with raises(DomainError) as denied:
        await service.deny(parent_id, pending.id, parent_note=None, idempotency_key="k2")

    assert failed.value.code is ErrorCode.NOT_AVAILABLE
    assert denied.value.code is ErrorCode.INVALID_STATE_TRANSITION
    assert await _status_of(db_session, pending.id) is ApprovalStatus.APPROVED
    assert job_queue.sent[-1].job is JobName.NOTIFY_CHILD_DECISION
    assert "approval.approved" in await _audit_actions(db_session, pending.id)
    assert purchases.calls == [pending.id]


async def test__list_approvals__inactive_trainer_keeps_only_the_unconfirmed_row_listed(
    builder: ServiceBuilder,
    db_session: AsyncSession,
    family: Family,
    pending: ApprovalView,
    purchases: FakePurchaseGateway,
) -> None:
    parent_id = family.parent.id
    trainer_id = family.trainer.id
    child_id = family.child.id
    unmarked = replace(_purchase(family, amount_cents=pending.amount_cents), subject_id=uuid7())
    purchases.error_after_call = ConnectionError("dropped")
    service = builder.approvals()
    with raises(DomainError):
        await service.approve(parent_id, pending.id, idempotency_key="k1")
    purchases.error_after_call = None
    assert await service.request(child_id, unmarked) is not None
    async with db_session.begin():
        trainer = await db_session.get_one(User, trainer_id)
        trainer.status = UserStatus.INACTIVE

    rows, _ = await service.list_approvals(
        parent_id, ApprovalStatus.PENDING, PageRequest(limit=10, after=None)
    )
    settled = await service.approve(parent_id, pending.id, idempotency_key="k1")

    assert [view.id for view in rows] == [pending.id]
    assert settled.status is ApprovalStatus.APPROVED
    assert purchases.calls == [pending.id]


async def test__approve__declined_retry_releases_the_unconfirmed_row(
    builder: ServiceBuilder,
    db_session: AsyncSession,
    family: Family,
    pending: ApprovalView,
    purchases: FakePurchaseGateway,
) -> None:
    parent_id = family.parent.id
    purchases.error = ConnectionError("dropped")
    service = builder.approvals()
    with raises(DomainError):
        await service.approve(parent_id, pending.id, idempotency_key="k1")
    purchases.error = PurchaseNotChargedError(ErrorCode.NOT_AVAILABLE, "event is full")
    with raises(DomainError):
        await service.approve(parent_id, pending.id, idempotency_key="k1")

    denied = await service.deny(parent_id, pending.id, parent_note=None, idempotency_key="k2")

    assert denied.status is ApprovalStatus.DENIED
    assert "approval.charge_not_taken" in await _audit_actions(db_session, pending.id)


@mark.parametrize("charged", [True, False])
async def test__approve__ended_link_settles_the_unconfirmed_row(
    builder: ServiceBuilder,
    db_session: AsyncSession,
    family: Family,
    pending: ApprovalView,
    purchases: FakePurchaseGateway,
    charged: bool,
) -> None:
    parent_id = family.parent.id
    if charged:
        purchases.error_after_call = ConnectionError("dropped")
    else:
        purchases.error = ConnectionError("dropped")
    service = builder.approvals()
    with raises(DomainError):
        await service.approve(parent_id, pending.id, idempotency_key="k1")
    purchases.error = None
    async with db_session.begin():
        link = (await db_session.execute(select(TrainerPlayerLink))).scalar_one()
        link.status = LinkStatus.INACTIVE

    if charged:
        settled = await service.approve(parent_id, pending.id, idempotency_key="k2")
    else:
        with raises(DomainError) as refused:
            await service.approve(parent_id, pending.id, idempotency_key="k2")
        assert refused.value.code is ErrorCode.INVALID_STATE_TRANSITION
        settled = await service.deny(parent_id, pending.id, parent_note=None, idempotency_key="k3")

    expected = ApprovalStatus.APPROVED if charged else ApprovalStatus.DENIED
    assert settled.status is expected
    assert purchases.calls == ([pending.id] if charged else [])


@mark.parametrize(
    argnames=(
        "cancel_error",
        "cancel_delay_seconds",
    ),
    argvalues=(
        param(
            ConnectionError("dropped"),
            0.0,
            id="cancel_raises",
        ),
        param(
            None,
            1.0,
            id="cancel_times_out",
        ),
    ),
)
async def test__approve__failing_cancel_keeps_the_row_unconfirmed(
    builder: ServiceBuilder,
    db_session: AsyncSession,
    family: Family,
    pending: ApprovalView,
    purchases: FakePurchaseGateway,
    clock: FrozenClock,
    monkeypatch: MonkeyPatch,
    cancel_error: Exception | None,
    cancel_delay_seconds: float,
) -> None:
    expected_marked_at = clock.now()
    parent_id = family.parent.id  # a rollback expires the fixture's objects
    approval_id = pending.id
    monkeypatch.setattr("src.services.approvals._GATEWAY_TIMEOUT_SECONDS", 0.05)
    purchases.error_after_call = ConnectionError("dropped")
    service = builder.approvals()
    with raises(DomainError):
        await service.approve(parent_id, approval_id, idempotency_key="k1")
    await _end_link(db_session)
    clock.advance(timedelta(hours=48))
    purchases.cancel_error = cancel_error
    purchases.cancel_delay_seconds = cancel_delay_seconds

    with raises(DomainError) as failed:
        await service.approve(parent_id, approval_id, idempotency_key="k2")
    with raises(DomainError) as denied:
        await service.deny(parent_id, approval_id, parent_note=None, idempotency_key="k3")
    marked_at = await _marked_at(db_session, approval_id)
    status = await _status_of(db_session, approval_id)
    purchases.cancel_error = None
    purchases.cancel_delay_seconds = 0.0
    settled = await service.approve(parent_id, approval_id, idempotency_key="k2")

    assert failed.value.code is ErrorCode.NOT_AVAILABLE
    assert denied.value.code is ErrorCode.NOT_AVAILABLE
    assert marked_at == expected_marked_at
    assert status is ApprovalStatus.PENDING
    assert settled.status is ApprovalStatus.APPROVED
    assert purchases.calls == [approval_id]


@mark.parametrize(
    argnames="is_link_ended",
    argvalues=(
        param(False, id="complete_again"),
        param(True, id="cancel_after_ended_link"),
    ),
)
async def test__approve__repeated_unknown_outcome_keeps_the_first_marker_time(
    builder: ServiceBuilder,
    db_session: AsyncSession,
    family: Family,
    pending: ApprovalView,
    purchases: FakePurchaseGateway,
    clock: FrozenClock,
    is_link_ended: bool,
) -> None:
    expected_marked_at = clock.now()
    expected_actions = ["approval.charge_unconfirmed", "approval.charge_unconfirmed"]
    parent_id = family.parent.id  # a rollback expires the fixture's objects
    approval_id = pending.id
    purchases.error = ConnectionError("dropped")
    service = builder.approvals()
    with raises(DomainError):
        await service.approve(parent_id, approval_id, idempotency_key="k1")
    if is_link_ended:
        await _end_link(db_session)
    clock.advance(timedelta(hours=1))

    with raises(DomainError) as failed:
        await service.approve(parent_id, approval_id, idempotency_key="k1")

    assert failed.value.code is ErrorCode.NOT_AVAILABLE
    assert await _marked_at(db_session, approval_id) == expected_marked_at
    assert await _audit_actions(db_session, approval_id) == expected_actions


@mark.parametrize(
    argnames="elapsed",
    argvalues=(
        param(timedelta(hours=1), id="within_ttl"),
        param(timedelta(days=30), id="overdue"),
    ),
)
async def test__deny__marked_row_without_a_charge_is_denied(
    builder: ServiceBuilder,
    db_session: AsyncSession,
    family: Family,
    pending: ApprovalView,
    purchases: FakePurchaseGateway,
    clock: FrozenClock,
    job_queue: InMemoryJobQueue,
    elapsed: timedelta,
) -> None:
    expected_actions = [
        "approval.charge_unconfirmed",
        "approval.charge_not_taken",
        "approval.denied",
    ]
    parent_id = family.parent.id  # a rollback expires the fixture's objects
    purchases.error = ConnectionError("dropped")
    service = builder.approvals()
    with raises(DomainError):
        await service.approve(parent_id, pending.id, idempotency_key="k1")
    purchases.error = None
    clock.advance(elapsed)

    denied = await service.deny(parent_id, pending.id, parent_note="No", idempotency_key="k2")

    assert (denied.status, denied.parent_note) == (ApprovalStatus.DENIED, "No")
    assert job_queue.sent[-1].job is JobName.NOTIFY_CHILD_DECISION
    assert sorted(await _audit_actions(db_session, pending.id)) == sorted(expected_actions)
    assert await _marked_at(db_session, pending.id) is None
    assert purchases.calls == []


@mark.parametrize(
    argnames="is_link_ended",
    argvalues=(
        param(False, id="linked"),
        param(True, id="ended_link"),
    ),
)
async def test__approve__overdue_marked_row_without_a_charge_expires(
    builder: ServiceBuilder,
    db_session: AsyncSession,
    family: Family,
    pending: ApprovalView,
    purchases: FakePurchaseGateway,
    clock: FrozenClock,
    is_link_ended: bool,
) -> None:
    parent_id = family.parent.id  # a rollback expires the fixture's objects
    purchases.error = ConnectionError("dropped")
    service = builder.approvals()
    with raises(DomainError):
        await service.approve(parent_id, pending.id, idempotency_key="k1")
    purchases.error = None
    if is_link_ended:
        await _end_link(db_session)
    clock.advance(timedelta(hours=48))

    with raises(DomainError) as refused:
        await service.approve(parent_id, pending.id, idempotency_key="k1")

    assert refused.value.code is ErrorCode.APPROVAL_NOT_PENDING
    assert await _status_of(db_session, pending.id) is ApprovalStatus.EXPIRED
    assert await _marked_at(db_session, pending.id) is None
    assert purchases.calls == []


@mark.parametrize("answer", [None, "charged", "not_charged"])
async def test__deny__unrecognised_cancel_answer_keeps_the_row_marked(
    builder: ServiceBuilder,
    db_session: AsyncSession,
    family: Family,
    pending: ApprovalView,
    purchases: FakePurchaseGateway,
    clock: FrozenClock,
    mocker: MockerFixture,
    answer: str | None,
) -> None:
    expected_marked_at = clock.now()
    parent_id = family.parent.id  # a rollback expires the fixture's objects
    purchases.error = ConnectionError("dropped")
    service = builder.approvals()
    with raises(DomainError):
        await service.approve(parent_id, pending.id, idempotency_key="k1")
    mocker.patch.object(target=purchases, attribute="cancel", return_value=answer)

    with raises(DomainError) as failed:
        await service.deny(parent_id, pending.id, parent_note=None, idempotency_key="k2")

    assert failed.value.code is ErrorCode.NOT_AVAILABLE
    assert await _status_of(db_session, pending.id) is ApprovalStatus.PENDING
    assert await _marked_at(db_session, pending.id) == expected_marked_at


async def test__approve__cancelled_purchase_is_not_charged_after_relink(
    builder: ServiceBuilder,
    db_session: AsyncSession,
    family: Family,
    pending: ApprovalView,
    purchases: FakePurchaseGateway,
) -> None:
    parent_id = family.parent.id  # a rollback expires the fixture's objects
    approval_id = pending.id
    purchases.error = ConnectionError("dropped")
    service = builder.approvals()
    with raises(DomainError):
        await service.approve(parent_id, approval_id, idempotency_key="k1")
    purchases.error = None
    await _end_link(db_session)
    with raises(DomainError):
        await service.approve(parent_id, approval_id, idempotency_key="k2")
    async with db_session.begin():
        link = (await db_session.execute(select(TrainerPlayerLink))).scalar_one()
        link.status = LinkStatus.ACTIVE

    with raises(PurchaseNotChargedError):
        await service.approve(parent_id, approval_id, idempotency_key="k3")

    assert purchases.calls == []
    assert await _status_of(db_session, approval_id) is ApprovalStatus.PENDING


async def test__approve__declined_first_attempt_leaves_the_row_deniable(
    builder: ServiceBuilder,
    db_session: AsyncSession,
    family: Family,
    pending: ApprovalView,
    purchases: FakePurchaseGateway,
) -> None:
    parent_id = family.parent.id  # a rollback expires the fixture's objects
    approval_id = pending.id
    purchases.error = PurchaseNotChargedError(ErrorCode.NOT_AVAILABLE, "event is full")
    service = builder.approvals()
    with raises(PurchaseNotChargedError):
        await service.approve(parent_id, approval_id, idempotency_key="k1")
    status = await _status_of(db_session, approval_id)
    marked_at = await _marked_at(db_session, approval_id)

    denied = await service.deny(parent_id, approval_id, parent_note=None, idempotency_key="k2")

    assert status is ApprovalStatus.PENDING
    assert marked_at is None
    assert denied.status is ApprovalStatus.DENIED


@mark.parametrize(
    argnames="is_approve_next",
    argvalues=(
        param(False, id="deny_again"),
        param(True, id="approve_next"),
    ),
)
async def test__deny__failed_commit_after_cancel_never_leads_to_a_charge(
    builder: ServiceBuilder,
    db_session: AsyncSession,
    family: Family,
    pending: ApprovalView,
    purchases: FakePurchaseGateway,
    clock: FrozenClock,
    is_approve_next: bool,
) -> None:
    expected_marked_at = clock.now()
    parent_id = family.parent.id  # a rollback expires the fixture's objects
    approval_id = pending.id
    purchases.error = ConnectionError("dropped")
    service = builder.approvals()
    with raises(DomainError):
        await service.approve(parent_id, approval_id, idempotency_key="k1")
    purchases.error = None
    listen(db_session.sync_session, "before_commit", _fail_commit, once=True)

    with raises(ConnectionError):
        await service.deny(parent_id, approval_id, parent_note=None, idempotency_key="k2")
    status_after_failure = await _status_of(db_session, approval_id)
    marked_at_after_failure = await _marked_at(db_session, approval_id)

    if is_approve_next:
        with raises(PurchaseNotChargedError):
            await service.approve(parent_id, approval_id, idempotency_key="k3")
    else:
        await service.deny(parent_id, approval_id, parent_note=None, idempotency_key="k2")

    expected_status = ApprovalStatus.PENDING if is_approve_next else ApprovalStatus.DENIED
    assert status_after_failure is ApprovalStatus.PENDING
    assert marked_at_after_failure == expected_marked_at
    assert await _status_of(db_session, approval_id) is expected_status
    assert await _marked_at(db_session, approval_id) is None
    assert purchases.calls == []


async def _end_link(session: AsyncSession) -> None:
    async with session.begin():
        link = (await session.execute(select(TrainerPlayerLink))).scalar_one()
        link.status = LinkStatus.INACTIVE


async def _marked_at(session: AsyncSession, approval_id: UUID) -> datetime | None:
    row = await read(
        session,
        lambda s: s.get_one(PurchaseApproval, approval_id, populate_existing=True),
    )
    return row.charge_unconfirmed_at


def _fail_commit(session: Session) -> None:
    raise ConnectionError("commit failed")


async def _turn_token_approval_off(session: AsyncSession, family: Family) -> None:
    async with session.begin():
        family.profile.token_spend_requires_approval = False
        session.add(family.profile)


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


async def test__approve__mails_child(
    builder: ServiceBuilder, family: Family, pending: ApprovalView, job_queue: InMemoryJobQueue
) -> None:
    await builder.approvals().approve(family.parent.id, pending.id, idempotency_key="k1")

    decisions = [item for item in job_queue.sent if item.job is JobName.NOTIFY_CHILD_DECISION]
    assert [item.job_id for item in decisions] == [f"notify_child_decision:{pending.id}:approved"]


async def test__approve__unverified_parent_is_refused_but_may_deny(
    builder: ServiceBuilder,
    db_session: AsyncSession,
    family: Family,
    pending: ApprovalView,
    purchases: FakePurchaseGateway,
) -> None:
    await _unverify(db_session, family.parent.id)
    parent_id = family.parent.id

    with raises(DomainError) as refused:
        await builder.approvals().approve(parent_id, pending.id, idempotency_key="k1")
    denied = await builder.approvals().deny(
        parent_id, pending.id, parent_note=None, idempotency_key="k2"
    )

    assert (refused.value.code, purchases.calls) == (ErrorCode.EMAIL_NOT_VERIFIED, [])
    assert denied.status is ApprovalStatus.DENIED


async def test__approve__unverified_parent_cannot_retry_an_unconfirmed_charge(
    builder: ServiceBuilder,
    db_session: AsyncSession,
    family: Family,
    pending: ApprovalView,
    purchases: FakePurchaseGateway,
) -> None:
    parent_id = family.parent.id
    purchases.error_after_call = ConnectionError("dropped")
    with raises(DomainError):
        await builder.approvals().approve(parent_id, pending.id, idempotency_key="k1")
    await _unverify(db_session, parent_id)

    with raises(DomainError) as refused:
        await builder.approvals().approve(parent_id, pending.id, idempotency_key="k1")

    assert refused.value.code is ErrorCode.EMAIL_NOT_VERIFIED
    assert purchases.calls == [pending.id]


async def test__request__direct_charge_needs_a_verified_parent(
    builder: ServiceBuilder, db_session: AsyncSession, family: Family
) -> None:
    await _unverify(db_session, family.parent.id)
    async with db_session.begin():
        family.profile.token_spend_requires_approval = False
        db_session.add(family.profile)

    with raises(DomainError) as refused:
        await builder.approvals().request(family.child.id, _purchase(family, token_amount=5))

    assert refused.value.code is ErrorCode.EMAIL_NOT_VERIFIED


async def _unverify(session: AsyncSession, user_id: UUID) -> None:
    async with session.begin():
        (await session.get_one(User, user_id)).is_email_verified = False
