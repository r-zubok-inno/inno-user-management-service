from dataclasses import dataclass
from datetime import timedelta
from uuid import uuid7

from pytest import fixture, mark, raises
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.errors import DomainError, ErrorCode
from src.core.ports import JobName
from src.core.security import PasswordHasher
from src.models.approvals import PurchaseApproval
from src.models.enums import ApprovalStatus, LinkStatus
from src.models.identity import User
from src.models.profiles import PlayerProfile
from src.services.approvals import NewPurchase
from src.services.factory import ServiceBuilder
from tests.fakes.clock import FrozenClock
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
