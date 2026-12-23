from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID, uuid4, uuid7

from src.core.context import RequestContext
from src.core.errors import DomainError, ErrorCode
from src.core.ports import Clock
from src.db.session import UnitOfWork
from src.models.enums import Role, UserStatus
from src.models.identity import ImpersonationSession
from src.repositories.impersonation import ImpersonationRepository
from src.repositories.users import UserRepository
from src.services.audit import AuditService
from src.services.sessions import IssuedTokens, SessionService
from src.services.tenancy import TenantContextService


@dataclass(frozen=True)
class ImpersonationStarted:
    session_id: UUID
    target_user_id: UUID
    expires_at: datetime
    tokens: IssuedTokens


class ImpersonationService:
    """Admin acts as another user. Every action goes through the audited `act` token (R-01)."""

    def __init__(
        self,
        *,
        uow: UnitOfWork,
        users: UserRepository,
        impersonations: ImpersonationRepository,
        sessions: SessionService,
        tenancy: TenantContextService,
        audit: AuditService,
        clock: Clock,
        ttl: timedelta,
    ) -> None:
        self._uow = uow
        self._users = users
        self._impersonations = impersonations
        self._sessions = sessions
        self._tenancy = tenancy
        self._audit = audit
        self._clock = clock
        self._ttl = ttl

    async def start(
        self, *, admin_id: UUID, target_id: UUID, reason: str, ctx: RequestContext
    ) -> ImpersonationStarted:
        """Check order is fixed by R-04: 404, super_admin 403, then status 409."""
        async with self._uow.begin():
            # Row lock (D-05): deactivate and erase must not commit between check and insert.
            target = await self._users.get_for_update(target_id)
            if target is None:
                raise DomainError(ErrorCode.NOT_FOUND, "User not found.")
            if target.role is Role.SUPER_ADMIN:
                raise DomainError(
                    ErrorCode.CANNOT_IMPERSONATE_ADMIN, "Cannot impersonate an admin."
                )
            if target.status is not UserStatus.ACTIVE:
                raise DomainError(ErrorCode.TARGET_NOT_ACTIVE, "Target user is not active.")
            now = self._clock.now()
            expires_at = now + self._ttl
            family_id = uuid4()
            trainer_id = await self._tenancy.default_trainer_id(target)
            tokens = await self._sessions.issue_pair(
                target,
                trainer_id=trainer_id,
                ctx=ctx,
                family_id=family_id,
                act_user_id=admin_id,
                expires_at=expires_at,
            )
            session_id = uuid7()
            self._impersonations.add(
                ImpersonationSession(
                    id=session_id,
                    admin_user_id=admin_id,
                    target_user_id=target.id,
                    family_id=family_id,
                    reason=reason,
                    started_at=now,
                    expires_at=expires_at,
                )
            )
            self._audit.record(
                "impersonation.started",
                actor_user_id=admin_id,
                target_type="user",
                target_id=target.id,
                metadata={"session_id": str(session_id)},
                ctx=ctx,
            )
        return ImpersonationStarted(session_id, target.id, expires_at, tokens)

    async def exit(self, *, family_id: UUID, ctx: RequestContext) -> None:
        async with self._uow.begin():
            row = await self._impersonations.get_by_family_for_update(family_id)
            now = self._clock.now()
            if row is None or row.ended_at is not None or row.expires_at <= now:
                raise DomainError(ErrorCode.IMPERSONATION_EXPIRED, "Impersonation session ended.")
            row.ended_at = now
            row.end_reason = "exit"
            await self._sessions.revoke_family(family_id)
            self._audit.record(
                "impersonation.ended",
                actor_user_id=row.admin_user_id,
                target_type="user",
                target_id=row.target_user_id,
                metadata={"session_id": str(row.id)},
                ctx=ctx,
            )
