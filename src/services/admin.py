from collections.abc import Mapping
from dataclasses import dataclass
from uuid import UUID

from src.core.config import Settings
from src.core.context import RequestContext
from src.core.errors import DomainError, ErrorCode
from src.core.pagination import Cursor, PageRequest, build_page
from src.core.ports import Clock
from src.core.rate_limit import RateLimiter
from src.core.security import PasswordHasher
from src.db.session import UnitOfWork
from src.models.enums import UserStatus
from src.models.identity import Profile, User
from src.models.profiles import CoachProfile, TrainerProfile
from src.repositories.admin import AdminRepository, UserFilter
from src.repositories.impersonation import ImpersonationRepository
from src.repositories.refresh_tokens import RefreshTokenRepository
from src.repositories.tenancy import TenancyRepository
from src.repositories.users import UserRepository
from src.services.audit import AuditService
from src.services.erasure import ErasureResult, ErasureService
from src.services.principal_cache import PrincipalCache
from src.services.token_issuer import OneTimeTokenIssuer

type PatchValue = str | bool | None
_USER_FIELDS = {"email_verified": "is_email_verified"}


@dataclass(frozen=True)
class AdminUserView:
    user: User
    profile: Profile
    trainer: TrainerProfile | None
    coach: CoachProfile | None


class AdminService:
    """Super-admin operations on the user directory. State changes audit in their transaction."""

    def __init__(
        self,
        *,
        uow: UnitOfWork,
        users: UserRepository,
        admin: AdminRepository,
        refresh_tokens: RefreshTokenRepository,
        impersonations: ImpersonationRepository,
        tenancy: TenancyRepository,
        issuer: OneTimeTokenIssuer,
        audit: AuditService,
        limiter: RateLimiter,
        hasher: PasswordHasher,
        principal_cache: PrincipalCache,
        erasure: ErasureService,
        clock: Clock,
        settings: Settings,
    ) -> None:
        self._uow = uow
        self._users = users
        self._admin = admin
        self._refresh_tokens = refresh_tokens
        self._impersonations = impersonations
        self._tenancy = tenancy
        self._issuer = issuer
        self._audit = audit
        self._limiter = limiter
        self._hasher = hasher
        self._cache = principal_cache
        self._erasure = erasure
        self._clock = clock
        self._settings = settings

    async def list_users(
        self, user_filter: UserFilter, page: PageRequest
    ) -> tuple[list[tuple[User, Profile]], str | None]:
        async with self._uow.begin():
            rows = await self._admin.list_users(user_filter, page)
        return build_page(rows, page.limit, key=lambda row: Cursor(row[0].created_at, row[0].id))

    async def get_user(self, user_id: UUID) -> AdminUserView:
        async with self._uow.begin():
            user = await self._users.get_by_id(user_id)
            if user is None:
                raise _not_found()
            return await self._view(user)

    async def update_user(
        self,
        *,
        admin_id: UUID,
        user_id: UUID,
        changes: Mapping[str, PatchValue],
        ctx: RequestContext,
    ) -> AdminUserView:
        async with self._uow.begin():
            user = await self._users.get_for_update(user_id)
            if user is None:
                raise _not_found()
            if user.status is UserStatus.DELETED:
                raise DomainError(ErrorCode.USER_ERASED, "User was erased.")
            profile = await self._users.get_profile(user_id)
            if profile is None:
                raise _not_found()
            changed: list[str] = []
            for name, value in changes.items():
                holder, attribute = (
                    (user, _USER_FIELDS[name]) if name in _USER_FIELDS else (profile, name)
                )
                if getattr(holder, attribute) != value:
                    setattr(holder, attribute, value)
                    changed.append(name)
            if changed:
                self._audit.record(
                    "user.updated_by_admin",
                    actor_user_id=admin_id,
                    target_type="user",
                    target_id=user_id,
                    metadata={"fields": ",".join(sorted(changed))},  # names only, never values
                    ctx=ctx,
                )
            view = await self._view(user)
        if "email_verified" in changed:
            await self._cache.invalidate(user_id)
        return view

    async def _view(self, user: User) -> AdminUserView:
        profile = await self._users.get_profile(user.id)
        if profile is None:
            raise _not_found()
        return AdminUserView(
            user=user,
            profile=profile,
            trainer=await self._admin.trainer_profile(user.id),
            coach=await self._admin.coach_profile(user.id),
        )

    async def erase(
        self, *, admin_id: UUID, user_id: UUID, reason: str | None, ctx: RequestContext
    ) -> ErasureResult:
        return await self._erasure.erase(
            admin_id=admin_id, target_id=user_id, reason=reason, ctx=ctx
        )


def _not_found() -> DomainError:
    return DomainError(ErrorCode.NOT_FOUND, "User not found.")
