from asyncio import sleep
from dataclasses import dataclass, field
from uuid import UUID

from src.core.errors import DomainError


@dataclass
class FakePurchaseGateway:
    calls: list[UUID] = field(default_factory=list)  # approval ids of completed calls
    error: DomainError | None = None
    delay_seconds: float = 0.0

    async def complete(
        self,
        *,
        approval_id: UUID,
        subject_type: str,
        subject_id: UUID,
        amount_cents: int | None,
        token_amount: int | None,
    ) -> None:
        if self.delay_seconds:
            await sleep(self.delay_seconds)
        if self.error is not None:
            raise self.error
        self.calls.append(approval_id)
