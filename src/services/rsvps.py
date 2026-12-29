from asyncio import timeout
from dataclasses import dataclass
from uuid import UUID, uuid5

from src.core.errors import DomainError, ErrorCode
from src.core.ports import EVENT_RSVP, Clock, PurchaseGateway
from src.db.session import UnitOfWork
from src.models.commerce import Event
from src.repositories.events import EventRepository
from src.repositories.players import PlayerRepository
from src.repositories.users import UserRepository
from src.services.approvals import ApprovalService, ApprovalView, NewPurchase

_DIRECT_BOOKINGS = UUID("6f1c1b0e-9f55-4d4e-9d0a-2d6c7b1f4a11")  # uuid5 namespace
_GATEWAY_TIMEOUT_SECONDS = 5.0


@dataclass(frozen=True)
class RsvpOutcome:
    event_id: UUID
    player_profile_id: UUID
    approval: ApprovalView | None  # None: booked now


class RsvpService:
    def __init__(
        self,
        *,
        uow: UnitOfWork,
        events: EventRepository,
        players: PlayerRepository,
        users: UserRepository,
        approvals: ApprovalService,
        purchases: PurchaseGateway,
        clock: Clock,
    ) -> None:
        self._uow = uow
        self._events = events
        self._players = players
        self._users = users
        self._approvals = approvals
        self._purchases = purchases
        self._clock = clock

    async def request(self, user_id: UUID, trainer_id: UUID, event_id: UUID) -> RsvpOutcome:
        async with self._uow.begin():
            event = await self._events.get(trainer_id, event_id)
            if event is None:
                raise _not_found()
            if event.starts_at <= self._clock.now():
                raise DomainError(ErrorCode.INVALID_STATE_TRANSITION, "The event has started.")
            child = await self._players.child_profile(user_id)
            player = child or await self._players.own_profile(user_id)
            if player is None:
                raise _not_found()
            if await self._events.is_booked(player.id, event.id):
                raise DomainError(ErrorCode.INVALID_STATE_TRANSITION, "Already booked.")
            if child is None:
                user = await self._users.get_by_id(user_id)
                if user is None or not user.is_email_verified:  # BR-012
                    raise DomainError(ErrorCode.EMAIL_NOT_VERIFIED, "Verify your email first.")
        if child is not None:
            # Outside our transaction: `ApprovalService` opens its own on the same session.
            approval = await self._approvals.request(
                user_id,
                NewPurchase(
                    trainer_id=trainer_id,
                    subject_type=EVENT_RSVP,
                    subject_id=event.id,
                    amount_cents=event.price_cents,
                    token_amount=event.token_price,
                ),
            )
            if approval is not None:
                return RsvpOutcome(event.id, player.id, approval)
        await self._book(player.id, trainer_id, event)
        return RsvpOutcome(event.id, player.id, None)

    async def _book(self, player_id: UUID, trainer_id: UUID, event: Event) -> None:
        """Direct purchase. The key is derived, so a retry cannot book twice."""
        try:
            async with timeout(_GATEWAY_TIMEOUT_SECONDS):
                await self._purchases.complete(
                    approval_id=uuid5(_DIRECT_BOOKINGS, f"{player_id}:{event.id}"),
                    player_profile_id=player_id,
                    trainer_id=trainer_id,
                    subject_type=EVENT_RSVP,
                    subject_id=event.id,
                    amount_cents=event.price_cents,
                    token_amount=event.token_price,
                )
        except TimeoutError as exc:
            raise DomainError(ErrorCode.NOT_AVAILABLE, "Booking service did not respond.") from exc


def _not_found() -> DomainError:
    return DomainError(ErrorCode.NOT_FOUND, "Not found.")
