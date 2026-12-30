from asyncio import sleep
from dataclasses import dataclass, field
from uuid import UUID

from src.core.errors import ErrorCode
from src.core.ports import ChargeState, PurchaseNotChargedError


@dataclass
class FakePurchaseGateway:
    calls: list[UUID] = field(default_factory=list)  # approval ids of completed calls
    error: Exception | None = None
    error_after_call: Exception | None = None  # charged, then the call fails
    delay_seconds: float = 0.0  # before the call takes effect
    delay_after_call_seconds: float = 0.0  # charged, but the answer is late
    cancel_error: Exception | None = None
    cancel_delay_seconds: float = 0.0
    cancelled: set[UUID] = field(default_factory=set)  # answered NOT_CHARGED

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
        if self.delay_seconds:
            await sleep(self.delay_seconds)
        if approval_id in self.cancelled:
            raise PurchaseNotChargedError(ErrorCode.NOT_AVAILABLE, "purchase was cancelled")
        if self.error is not None:
            raise self.error
        self.calls.append(approval_id)
        if self.delay_after_call_seconds:
            await sleep(self.delay_after_call_seconds)
        if self.error_after_call is not None:
            raise self.error_after_call

    async def cancel(self, *, approval_id: UUID) -> ChargeState:
        if self.cancel_delay_seconds:
            await sleep(self.cancel_delay_seconds)
        if self.cancel_error is not None:
            raise self.cancel_error
        if self.error is not None and not isinstance(self.error, PurchaseNotChargedError):
            raise self.error
        if approval_id in self.calls:
            return ChargeState.CHARGED
        self.cancelled.add(approval_id)
        return ChargeState.NOT_CHARGED
