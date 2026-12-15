from dataclasses import dataclass
from uuid import UUID

from src.core.ports import ObjectStorage
from src.db.session import UnitOfWork
from src.models.enums import Role
from src.repositories.tenancy import TenancyRepository


@dataclass(frozen=True)
class ContextView:
    trainer_id: UUID
    business_name: str
    slug: str
    logo_url: str | None
    is_current: bool
    linked_player_profile_ids: list[UUID]


class ContextService:
    def __init__(
        self, *, uow: UnitOfWork, tenancy: TenancyRepository, storage: ObjectStorage
    ) -> None:
        self._uow = uow
        self._tenancy = tenancy
        self._storage = storage

    async def list_contexts(
        self, *, user_id: UUID, role: Role, current_trainer_id: UUID | None
    ) -> list[ContextView]:
        async with self._uow.begin():
            if role is Role.COACH:
                coach_trainer = await self._tenancy.coach_trainer_id(user_id)
                trainer_ids = [coach_trainer] if coach_trainer else []
                profile_ids: dict[UUID, list[UUID]] = {}
            else:
                trainer_ids = await self._tenancy.player_trainer_ids(user_id)  # newest first
                profile_ids = await self._tenancy.linked_profile_ids_by_trainer(user_id)
            rows = await self._tenancy.trainer_rows(trainer_ids)
        return [
            ContextView(
                trainer_id=trainer_id,
                business_name=rows[trainer_id].business_name,
                slug=rows[trainer_id].slug,
                logo_url=self._logo_url(rows[trainer_id].logo_key),
                is_current=trainer_id == current_trainer_id,
                linked_player_profile_ids=profile_ids.get(trainer_id, []),
            )
            for trainer_id in trainer_ids
            if trainer_id in rows
        ]

    def _logo_url(self, logo_key: str | None) -> str | None:
        return self._storage.url_for(logo_key) if logo_key else None
