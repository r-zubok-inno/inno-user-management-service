from asyncio import timeout
from collections.abc import Sequence
from uuid import UUID

from src.core.errors import DomainError, ErrorCode
from src.core.ports import RsvpGateway

_RSVP_TIMEOUT_SECONDS = 3.0


class CommitmentGuard:
    """One rule for ending a trainer-player link, parent or trainer initiated (TASK-002 OI-02.1).

    Called once without locks and again under the link lock; the call is bounded by a timeout.
    """

    def __init__(self, rsvp: RsvpGateway) -> None:
        self._rsvp = rsvp

    async def ensure_none(self, player_profile_id: UUID, trainer_ids: Sequence[UUID]) -> None:
        if not trainer_ids:
            return
        try:
            async with timeout(_RSVP_TIMEOUT_SECONDS):
                blocking = await self._rsvp.future_paid_commitment_ids(
                    player_profile_id=player_profile_id, trainer_ids=trainer_ids
                )
        except TimeoutError as exc:
            raise DomainError(ErrorCode.NOT_AVAILABLE, "Booking service did not respond.") from exc
        if blocking:
            raise DomainError(
                ErrorCode.ACTIVE_COMMITMENTS,
                "A paid booking blocks this change.",
                details={"count": str(len(blocking)), "rsvp_ids": [str(item) for item in blocking]},
            )
