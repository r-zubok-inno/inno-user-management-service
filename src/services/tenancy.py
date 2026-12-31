from uuid import UUID

from src.models.enums import Role
from src.models.identity import User
from src.repositories.tenancy import TenancyRepository


class TenantContextService:
    """Single place that answers "may this user act under that trainer?" (decision A5)."""

    def __init__(self, links: TenancyRepository) -> None:
        self._links = links

    async def default_trainer_id(self, user: User) -> UUID | None:
        match user.role:
            case Role.TRAINER:
                return user.id
            case Role.PLAYER:
                trainer_ids = await self._links.player_trainer_ids(user.id)
                return trainer_ids[0] if trainer_ids else None
            case Role.COACH:
                return await self._links.coach_trainer_id(user.id)
            case _:
                return None

    async def is_valid(self, user: User, trainer_id: UUID | None) -> bool:
        if user.role is Role.TRAINER:
            return trainer_id == user.id
        if trainer_id is None:
            return user.role in (Role.SUPER_ADMIN, Role.PLAYER, Role.COACH)
        if user.role is Role.PLAYER:
            return trainer_id in await self._links.player_trainer_ids(user.id)
        if user.role is Role.COACH:
            return trainer_id == await self._links.coach_trainer_id(user.id)
        return False
