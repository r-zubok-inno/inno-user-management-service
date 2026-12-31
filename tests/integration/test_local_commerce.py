"""The local purchase and RSVP adapters, on real committed transactions."""

from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID, uuid4

from pytest import fixture, mark, raises
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from src.core.errors import ErrorCode
from src.core.ports import EVENT_RSVP, ChargeState, PurchaseNotChargedError
from src.core.security import PasswordHasher
from src.db.session import create_session_factory
from src.integrations.local_commerce import LocalPurchaseGateway, LocalRsvpGateway
from src.models.commerce import Rsvp
from tests.fakes.clock import FrozenClock
from tests.helpers import create_event, create_trainer

pytestmark = mark.integration


@dataclass(frozen=True)
class Booking:
    trainer_id: UUID
    event_id: UUID
    player_id: UUID


@fixture
async def booking(
    migrated_engine: AsyncEngine,
    clean_committed_data: None,
    hasher: PasswordHasher,
    clock: FrozenClock,
) -> Booking:
    async with AsyncSession(migrated_engine, expire_on_commit=False) as session:
        trainer = await create_trainer(session, hasher)
        event = await create_event(session, trainer, starts_at=clock.now() + timedelta(days=1))
    return Booking(trainer.id, event.id, uuid4())


@fixture
def purchases(migrated_engine: AsyncEngine, clock: FrozenClock) -> LocalPurchaseGateway:
    return LocalPurchaseGateway(create_session_factory(migrated_engine), clock)


async def test__local_purchase__repeating_one_approval_books_once(
    migrated_engine: AsyncEngine, purchases: LocalPurchaseGateway, booking: Booking
) -> None:
    approval_id = uuid4()

    await _complete(purchases, booking, approval_id)
    await _complete(purchases, booking, approval_id)

    assert await _approval_ids(migrated_engine) == [approval_id]


async def test__local_purchase__cancel_before_complete_blocks_the_booking(
    purchases: LocalPurchaseGateway, booking: Booking
) -> None:
    approval_id = uuid4()

    state = await purchases.cancel(approval_id=approval_id)
    with raises(PurchaseNotChargedError) as refused:
        await _complete(purchases, booking, approval_id)

    assert state is ChargeState.NOT_CHARGED
    assert refused.value.code is ErrorCode.NOT_AVAILABLE


async def test__local_purchase__cancel_after_complete_reports_charged(
    purchases: LocalPurchaseGateway, booking: Booking
) -> None:
    approval_id = uuid4()
    await _complete(purchases, booking, approval_id)

    state = await purchases.cancel(approval_id=approval_id)

    assert state is ChargeState.CHARGED


@mark.parametrize(
    ("subject_type", "known_event", "code"),
    [("content", True, ErrorCode.NOT_AVAILABLE), (EVENT_RSVP, False, ErrorCode.NOT_FOUND)],
)
async def test__local_purchase__refuses_what_it_cannot_book(
    subject_type: str,
    known_event: bool,
    code: ErrorCode,
    purchases: LocalPurchaseGateway,
    booking: Booking,
) -> None:
    with raises(PurchaseNotChargedError) as refused:
        await purchases.complete(
            approval_id=uuid4(),
            player_profile_id=booking.player_id,
            trainer_id=booking.trainer_id,
            subject_type=subject_type,
            subject_id=booking.event_id if known_event else uuid4(),
            amount_cents=2500,
            token_amount=None,
        )

    assert refused.value.code is code


async def test__local_purchase__started_event_is_not_booked(
    purchases: LocalPurchaseGateway, booking: Booking, clock: FrozenClock
) -> None:
    clock.advance(timedelta(days=2))

    with raises(PurchaseNotChargedError) as refused:
        await _complete(purchases, booking, uuid4())

    assert refused.value.code is ErrorCode.INVALID_STATE_TRANSITION


async def test__local_purchase__second_approval_for_one_seat_is_refused(
    migrated_engine: AsyncEngine, purchases: LocalPurchaseGateway, booking: Booking
) -> None:
    first = uuid4()
    await _complete(purchases, booking, first)

    with raises(PurchaseNotChargedError) as refused:
        await _complete(purchases, booking, uuid4())

    assert refused.value.code is ErrorCode.INVALID_STATE_TRANSITION
    assert await _approval_ids(migrated_engine) == [first]


async def test__local_rsvp__lists_confirmed_bookings_until_the_event_starts(
    migrated_engine: AsyncEngine,
    purchases: LocalPurchaseGateway,
    booking: Booking,
    clock: FrozenClock,
) -> None:
    rsvps = LocalRsvpGateway(create_session_factory(migrated_engine), clock)
    await _complete(purchases, booking, uuid4())
    async with AsyncSession(migrated_engine) as session:
        rsvp_id = (await session.execute(select(Rsvp.id))).scalar_one()

    before = await rsvps.future_paid_commitment_ids(
        player_profile_id=booking.player_id, trainer_ids=[booking.trainer_id]
    )
    clock.advance(timedelta(days=1))
    after = await rsvps.future_paid_commitment_ids(
        player_profile_id=booking.player_id, trainer_ids=[booking.trainer_id]
    )

    assert (before, after) == ([rsvp_id], [])


async def _complete(gateway: LocalPurchaseGateway, booking: Booking, approval_id: UUID) -> None:
    await gateway.complete(
        approval_id=approval_id,
        player_profile_id=booking.player_id,
        trainer_id=booking.trainer_id,
        subject_type=EVENT_RSVP,
        subject_id=booking.event_id,
        amount_cents=2500,
        token_amount=None,
    )


async def _approval_ids(engine: AsyncEngine) -> list[UUID]:
    async with AsyncSession(engine) as session:
        return list((await session.execute(select(Rsvp.approval_id))).scalars())
