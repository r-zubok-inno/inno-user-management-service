"""Stand-in for Epic-02/05 while they do not exist. Records bookings; moves NO money."""

from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from typing import Self
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.config import Settings
from src.core.errors import ErrorCode
from src.core.ports import (
    EVENT_RSVP,
    ChargeState,
    Clock,
    PurchaseGateway,
    PurchaseNotChargedError,
    RsvpGateway,
)
from src.db.session import SessionFactory
from src.integrations.stub_gateways import NoCommitmentsRsvpGateway, UnavailablePurchaseGateway
from src.models.commerce import Event, Rsvp
from src.models.enums import RsvpStatus


class LocalPurchaseGateway:
    """Local ledger. Joins the caller's transaction, so booking and approval commit together.

    Without a caller it uses its own transaction. Idempotent by `approval_id`.
    """

    def __init__(
        self, sessions: SessionFactory, clock: Clock, *, caller: AsyncSession | None = None
    ) -> None:
        self._sessions = sessions
        self._clock = clock
        self._caller = caller

    def joined(self, session: AsyncSession) -> Self:
        return type(self)(self._sessions, self._clock, caller=session)

    async def complete(
        self,
        *,
        approval_id: UUID,
        player_profile_id: UUID,
        trainer_id: UUID,
        subject_type: str,
        subject_id: UUID,
        amount_cents: int | None,
        token_amount: int | None,
    ) -> None:
        if subject_type != EVENT_RSVP:
            raise _not_charged(ErrorCode.NOT_AVAILABLE, "This purchase type is not available yet.")
        async with self._transaction() as session:
            row = await _by_approval(session, approval_id)
            if row is None:
                event = await session.get(Event, subject_id)
                if event is None or event.trainer_id != trainer_id:
                    raise _not_charged(ErrorCode.NOT_FOUND, "Not found.")
                if event.starts_at <= self._clock.now():
                    raise _not_charged(ErrorCode.INVALID_STATE_TRANSITION, "The event has started.")
                await session.execute(
                    insert(Rsvp)
                    .values(
                        approval_id=approval_id,
                        player_profile_id=player_profile_id,
                        trainer_id=trainer_id,
                        event_id=subject_id,
                        amount_cents=amount_cents,
                        token_amount=token_amount,
                        status=RsvpStatus.CONFIRMED,
                    )
                    .on_conflict_do_nothing()
                )
                row = await _by_approval(session, approval_id)
            if row is None:  # the other unique index: this player already has the event
                raise _not_charged(ErrorCode.INVALID_STATE_TRANSITION, "Already booked.")
            if row.status is RsvpStatus.CANCELLED:
                raise _not_charged(ErrorCode.NOT_AVAILABLE, "The purchase was cancelled.")

    async def cancel(self, *, approval_id: UUID) -> ChargeState:
        """A tombstone takes the unique key, so a late `complete` cannot book."""
        async with self._transaction() as session:
            await session.execute(
                insert(Rsvp)
                .values(approval_id=approval_id, status=RsvpStatus.CANCELLED)
                .on_conflict_do_nothing(index_elements=[Rsvp.approval_id])
            )
            row = await _by_approval(session, approval_id)
        charged = row is not None and row.status is RsvpStatus.CONFIRMED
        return ChargeState.CHARGED if charged else ChargeState.NOT_CHARGED

    @asynccontextmanager
    async def _transaction(self) -> AsyncIterator[AsyncSession]:
        if self._caller is not None and self._caller.in_transaction():
            # Savepoint: a refusal or database error leaves the caller's transaction usable.
            async with self._caller.begin_nested():
                yield self._caller
            return
        async with self._sessions() as session, session.begin():
            yield session


class LocalRsvpGateway:
    def __init__(self, sessions: SessionFactory, clock: Clock) -> None:
        self._sessions = sessions
        self._clock = clock

    async def future_paid_commitment_ids(
        self, *, player_profile_id: UUID, trainer_ids: Sequence[UUID]
    ) -> Sequence[UUID]:
        statement = (
            select(Rsvp.id)
            .join(Event, Event.id == Rsvp.event_id)
            .where(
                Rsvp.player_profile_id == player_profile_id,
                Rsvp.trainer_id.in_(trainer_ids),
                Rsvp.status == RsvpStatus.CONFIRMED,
                Event.starts_at > self._clock.now(),
            )
            .order_by(Rsvp.id)
        )
        async with self._sessions() as session:
            return list((await session.execute(statement)).scalars())


def build_commerce_gateways(
    settings: Settings, sessions: SessionFactory, clock: Clock
) -> tuple[RsvpGateway, PurchaseGateway]:
    """The local adapters move no money: without the explicit opt-in the refusing stubs stay."""
    if not settings.local_commerce_enabled:
        return NoCommitmentsRsvpGateway(), UnavailablePurchaseGateway()
    return LocalRsvpGateway(sessions, clock), LocalPurchaseGateway(sessions, clock)


async def _by_approval(session: AsyncSession, approval_id: UUID) -> Rsvp | None:
    result = await session.execute(select(Rsvp).where(Rsvp.approval_id == approval_id))
    return result.scalar_one_or_none()


def _not_charged(code: ErrorCode, message: str) -> PurchaseNotChargedError:
    return PurchaseNotChargedError(code, message)
