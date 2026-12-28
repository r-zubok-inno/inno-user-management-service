from asyncio import sleep
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from uuid import UUID


@dataclass
class FakeRsvpGateway:
    blocked: set[tuple[UUID, UUID]] = field(default_factory=set)  # (player_profile_id, trainer_id)
    calls: list[tuple[UUID, tuple[UUID, ...]]] = field(default_factory=list)
    delay_seconds: float = 0.0
    on_call: Callable[[], None] | None = None

    async def count_future_paid_commitments(
        self, *, player_profile_id: UUID, trainer_ids: Sequence[UUID]
    ) -> int:
        self.calls.append((player_profile_id, tuple(trainer_ids)))
        if self.on_call is not None:
            self.on_call()
        if self.delay_seconds:
            await sleep(self.delay_seconds)
        return sum((player_profile_id, trainer_id) in self.blocked for trainer_id in trainer_ids)
