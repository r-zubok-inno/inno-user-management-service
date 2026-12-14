from uuid import UUID

from src.models.enums import Role
from src.models.identity import User


class TenantContextService:
    """Seam for tenant-link rules (decision A5). Denies by default.

    P1 knows exactly two allowed shapes: a trainer in its own tenant, and a principal that
    carries no tenant at all. Any other tenant claim is refused until P2 adds link lookups.
    """

    async def default_trainer_id(self, user: User) -> UUID | None:
        return user.id if user.role is Role.TRAINER else None

    async def is_valid(self, user: User, trainer_id: UUID | None) -> bool:
        if user.role is Role.TRAINER:
            return trainer_id == user.id
        if user.role in (Role.SUPER_ADMIN, Role.PLAYER, Role.COACH):
            return trainer_id is None
        return False
