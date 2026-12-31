from uuid import UUID

from src.core.context import RequestContext
from src.core.errors import DomainError, ErrorCode
from src.db.session import UnitOfWork
from src.models.enums import LinkStatus, Role
from src.repositories.players import PlayerRepository
from src.services.audit import AuditService
from src.services.commitments import CommitmentGuard
from src.services.principal_cache import PrincipalCache

_AUDIT_LINK_ENDED = "trainer_link.ended"


class TrainerPlayersService:
    """Trainer-side actions on the trainer-player graph (TASK-002 OI-02.1)."""

    def __init__(
        self,
        *,
        uow: UnitOfWork,
        players: PlayerRepository,
        commitments: CommitmentGuard,
        audit: AuditService,
        principal_cache: PrincipalCache,
    ) -> None:
        self._uow = uow
        self._players = players
        self._commitments = commitments
        self._audit = audit
        self._cache = principal_cache

    async def end_link(
        self,
        *,
        trainer_id: UUID,
        player_profile_id: UUID,
        act_user_id: UUID | None = None,
        ctx: RequestContext | None = None,
    ) -> None:
        """Idempotent. Commitments are checked without locks, then again under the link lock
        (01.04#3).
        """
        async with self._uow.begin():
            link = await self._players.get_link(trainer_id, player_profile_id)
            if link is None:
                raise DomainError(ErrorCode.NOT_FOUND, "Not found.")
            if link.status is LinkStatus.INACTIVE:
                return
        await self._commitments.ensure_none(player_profile_id, [trainer_id])
        async with self._uow.begin():
            link = await self._players.get_link(trainer_id, player_profile_id, for_update=True)
            if link is None or link.status is LinkStatus.INACTIVE:
                return  # lost a race with another unlink: the end state is the requested one
            profile = await self._players.get_profile(player_profile_id)
            if profile is None:
                raise DomainError(ErrorCode.NOT_FOUND, "Not found.")
            # Again under the link lock: a booking may have landed since the unlocked check.
            await self._commitments.ensure_none(player_profile_id, [trainer_id])
            link.status = LinkStatus.INACTIVE
            self._audit.record(
                _AUDIT_LINK_ENDED,
                actor_user_id=trainer_id,
                act_user_id=act_user_id,
                target_type="player_profile",
                target_id=player_profile_id,
                metadata={
                    "initiator": "trainer",
                    "actor_role": Role.TRAINER.value,
                    "trainer_id": str(trainer_id),
                },
                ctx=ctx,
            )
            affected = [
                user_id
                for user_id in (profile.owner_user_id, profile.login_user_id)
                if user_id is not None
            ]
        for user_id in affected:
            await self._cache.invalidate(user_id)
