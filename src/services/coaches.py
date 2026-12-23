from collections.abc import Mapping
from uuid import UUID

from src.core.context import RequestContext
from src.core.errors import DomainError, ErrorCode
from src.core.pagination import Cursor, PageRequest, build_page
from src.db.session import UnitOfWork
from src.models.enums import UserStatus
from src.models.profiles import CoachProfile
from src.repositories.coaches import CoachRepository, CoachRow, PublicCoachRow
from src.repositories.users import UserRepository
from src.services.audit import AuditService
from src.services.principal_cache import PrincipalCache, invalidate_after_commit

type CoachFieldValue = str | bool | list[dict[str, str | int | None]] | None

_AUDIT_COACH_DEACTIVATED = "coach.deactivated"
_EDITABLE = frozenset({"bio", "credentials", "certifications", "is_public"})


class CoachService:
    def __init__(
        self,
        *,
        uow: UnitOfWork,
        coaches: CoachRepository,
        users: UserRepository,
        audit: AuditService,
        principal_cache: PrincipalCache,
    ) -> None:
        self._uow = uow
        self._coaches = coaches
        self._users = users
        self._audit = audit
        self._cache = principal_cache

    async def get_own(self, user_id: UUID) -> CoachProfile:
        async with self._uow.begin():
            coach = await self._coaches.get_active_by_user(user_id)
        if coach is None:
            raise _not_found()
        return coach

    async def update_own(
        self, user_id: UUID, changes: Mapping[str, CoachFieldValue]
    ) -> CoachProfile:
        """`changes` holds only fields the client sent (model_dump(exclude_unset=True))."""
        async with self._uow.begin():
            # Same user row lock as erasure, so no profile text is written back after it.
            user = await self._users.get_for_update(user_id)
            if user is None or user.status is not UserStatus.ACTIVE:
                raise _not_found()
            coach = await self._coaches.get_active_by_user(user_id, for_update=True)
            if coach is None:
                raise _not_found()
            for name, new_value in changes.items():
                if name in _EDITABLE:
                    setattr(coach, name, new_value)
        return coach

    async def list_for_trainer(
        self, trainer_id: UUID, page: PageRequest, *, is_active: bool | None = None
    ) -> tuple[list[CoachRow], str | None]:
        async with self._uow.begin():
            rows = await self._coaches.list_for_trainer(trainer_id, page, is_active=is_active)
        return build_page(
            rows, page.limit, key=lambda row: Cursor(row.coach.created_at, row.coach.id)
        )

    async def deactivate(
        self,
        *,
        trainer_id: UUID,
        coach_id: UUID,
        act_user_id: UUID | None = None,
        ctx: RequestContext | None = None,
    ) -> CoachRow:
        """Another tenant's coach is reported as missing."""
        async with self._uow.begin():
            row = await self._coaches.lock_for_trainer(trainer_id, coach_id)
            if row is None:
                raise _not_found()
            if not row.coach.is_active:
                raise DomainError(
                    ErrorCode.INVALID_STATE_TRANSITION, "The coach is already inactive."
                )
            row.coach.is_active = False
            self._audit.record(
                _AUDIT_COACH_DEACTIVATED,
                actor_user_id=trainer_id,
                act_user_id=act_user_id,
                target_type="coach_profile",
                target_id=coach_id,
                metadata={"trainer_id": str(trainer_id)},
                ctx=ctx,
            )
        await invalidate_after_commit(
            self._cache.invalidate(row.coach.user_id), user_count=1, trainer_id=trainer_id
        )
        return row

    async def get_public(self, coach_id: UUID) -> PublicCoachRow:
        async with self._uow.begin():
            row = await self._coaches.find_public(coach_id)
        if row is None:
            raise _not_found()
        return row


def _not_found() -> DomainError:
    return DomainError(ErrorCode.NOT_FOUND, "Not found.")
