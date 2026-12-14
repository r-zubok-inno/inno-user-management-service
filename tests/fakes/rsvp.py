from dataclasses import dataclass, field
from uuid import UUID


@dataclass
class FakeRsvpGateway:
    blocked: set[tuple[UUID, UUID]] = field(default_factory=set)  # (player_profile_id, trainer_id)

    async def has_future_paid_commitments(
        self, *, player_profile_id: UUID, trainer_id: UUID
    ) -> bool:
        return (player_profile_id, trainer_id) in self.blocked
