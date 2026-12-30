from asyncio import timeout
from dataclasses import dataclass
from uuid import UUID, uuid5

from structlog import get_logger

from src.core.context import RequestContext
from src.core.errors import DomainError, ErrorCode
from src.core.ports import EVENT_RSVP, Clock, PurchaseGateway
from src.db.session import UnitOfWork
from src.models.commerce import Event
from src.models.enums import LinkStatus, UserStatus
from src.models.profiles import PlayerProfile
from src.repositories.events import EventRepository
from src.repositories.players import PlayerRepository
from src.repositories.users import UserRepository
from src.services.approvals import ApprovalService, ApprovalView, NewPurchase
from src.services.audit import AuditService

_DIRECT_BOOKINGS = UUID("6f1c1b0e-9f55-4d4e-9d0a-2d6c7b1f4a11")  # uuid5 namespace
_GATEWAY_TIMEOUT_SECONDS = 5.0
_BOOKED = "rsvp.booked"
_PLAYER = "player_profile_id"
_log = get_logger(__name__)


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
        audit: AuditService,
        clock: Clock,
    ) -> None:
        self._uow = uow
        self._events = events
        self._players = players
        self._users = users
        self._approvals = approvals
        self._purchases = purchases
        self._audit = audit
        self._clock = clock

    async def request(
        self,
        user_id: UUID,
        trainer_id: UUID,
        event_id: UUID,
        *,
        act_user_id: UUID | None = None,
        ctx: RequestContext | None = None,
    ) -> RsvpOutcome:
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
            booked = await self._events.booking_key(player.id, event.id)
            # A direct booking is repeatable: the client may not have seen the first answer.
            is_retry = booked == _direct_key(player.id, event.id)
            if booked is not None and not is_retry:
                raise DomainError(ErrorCode.INVALID_STATE_TRANSITION, "Already booked.")
            if child is None:
                user = await self._users.get_by_id(user_id)
                if user is None or not user.is_email_verified:  # BR-012
                    raise DomainError(ErrorCode.EMAIL_NOT_VERIFIED, "Verify your email first.")
        if child is not None and not is_retry:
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
        # A child gets here without a parent's approval only while the setting still allows it.
        await self._book(
            user_id,
            player,
            trainer_id,
            event,
            act_user_id,
            ctx,
            unapproved_child=child is not None and not is_retry,
        )
        return RsvpOutcome(event.id, player.id, None)

    async def _book(
        self,
        actor_user_id: UUID,
        player: PlayerProfile,
        trainer_id: UUID,
        event: Event,
        act_user_id: UUID | None,
        ctx: RequestContext | None,
        *,
        unapproved_child: bool,
    ) -> None:
        """Direct purchase. The key is derived, so a retry cannot book twice.

        The owner, child profile and link rows stay locked across the gateway call, as on
        approval, so the link cannot end in between. The local adapter writes in this transaction;
        an external one commits on its own, and a retry then writes the missing audit row.
        """
        async with self._uow.begin():
            owner = await self._users.get_for_update(player.owner_user_id)
            if owner is None or owner.status is not UserStatus.ACTIVE:
                raise _not_found()
            if unapproved_child:
                await self._check_approval_still_off(player)
            if not await self._users.lock_active_trainer_for_share(trainer_id):
                raise _not_found()
            link = await self._players.get_link(trainer_id, player.id, for_update=True)
            if link is None or link.status is not LinkStatus.ACTIVE:
                raise _not_found()
            await self._complete(player.id, trainer_id, event)
            if not await self._audit.has_entry(
                _BOOKED, target_type="event", target_id=event.id, key=_PLAYER, value=str(player.id)
            ):
                self._audit.record(
                    _BOOKED,
                    actor_user_id=actor_user_id,
                    act_user_id=act_user_id,
                    target_type="event",
                    target_id=event.id,
                    metadata={_PLAYER: str(player.id)},
                    ctx=ctx,
                )

    async def _check_approval_still_off(self, player: PlayerProfile) -> None:
        """The parent may have turned approval on since `ApprovalService.request` answered."""
        profile = await self._players.get_owned_dependent(
            player.owner_user_id, player.id, for_update=True
        )
        if profile is None:
            raise _not_found()
        if profile.token_spend_requires_approval:
            raise DomainError(
                ErrorCode.INVALID_STATE_TRANSITION, "Parent approval is now required. Try again."
            )

    async def _complete(self, player_id: UUID, trainer_id: UUID, event: Event) -> None:
        try:
            async with timeout(_GATEWAY_TIMEOUT_SECONDS):
                await self._purchases.complete(
                    approval_id=_direct_key(player_id, event.id),
                    player_profile_id=player_id,
                    trainer_id=trainer_id,
                    subject_type=EVENT_RSVP,
                    subject_id=event.id,
                    amount_cents=event.price_cents,
                    token_amount=event.token_price,
                )
        except DomainError:
            raise
        except Exception as exc:  # the outcome is unknown; a repeat of the request is safe
            # Type only: an adapter's message may carry payment or client data.
            _log.warning(
                "booking_outcome_unknown", event_id=str(event.id), error=type(exc).__name__
            )
            raise DomainError(ErrorCode.NOT_AVAILABLE, "Booking service did not respond.") from exc


def _direct_key(player_id: UUID, event_id: UUID) -> UUID:
    return uuid5(_DIRECT_BOOKINGS, f"{player_id}:{event_id}")


def _not_found() -> DomainError:
    return DomainError(ErrorCode.NOT_FOUND, "Not found.")
