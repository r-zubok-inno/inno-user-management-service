from asyncio import sleep
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from uuid import NAMESPACE_OID, UUID, uuid5


@dataclass
class FakeRsvpGateway:
    blocked: set[tuple[UUID, UUID]] = field(default_factory=set)  # (player_profile_id, trainer_id)
    calls: list[tuple[UUID, tuple[UUID, ...]]] = field(default_factory=list)
    delay_seconds: float = 0.0
    on_call: Callable[[], None] | None = None

    async def future_paid_commitment_ids(
        self, *, player_profile_id: UUID, trainer_ids: Sequence[UUID]
    ) -> Sequence[UUID]:
        self.calls.append((player_profile_id, tuple(trainer_ids)))
        if self.on_call is not None:
            self.on_call()
        if self.delay_seconds:
            await sleep(self.delay_seconds)
        return [
            uuid5(NAMESPACE_OID, f"{player_profile_id}:{trainer_id}")
            for trainer_id in trainer_ids
            if (player_profile_id, trainer_id) in self.blocked
        ]
