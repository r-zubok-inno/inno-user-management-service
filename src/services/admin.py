from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import timedelta
from secrets import token_urlsafe
from uuid import UUID, uuid7

from src.core.config import Settings
from src.core.context import RequestContext
from src.core.errors import DomainError, ErrorCode
from src.core.pagination import Cursor, PageRequest, build_page
from src.core.ports import Clock, JobName
from src.core.rate_limit import RESEND_INVITE_PER_TARGET, RateLimiter
from src.core.security import PasswordHasher
from src.db.session import UnitOfWork
from src.models.enums import OneTimeTokenPurpose, Role, UserStatus
from src.models.identity import Profile, User, UserStatusChange
from src.models.profiles import CoachProfile, TrainerProfile
from src.repositories.admin import AdminRepository, UserFilter
from src.repositories.impersonation import ImpersonationRepository
from src.repositories.refresh_tokens import RefreshTokenRepository
from src.repositories.tenancy import TenancyRepository
from src.repositories.users import UserRepository
from src.services.audit import AuditService
from src.services.erasure import ErasureResult, ErasureService
from src.services.principal_cache import PrincipalCache, invalidate_after_commit
from src.services.token_issuer import OneTimeTokenIssuer

type PatchValue = str | bool | None
_USER_FIELDS = {"email_verified": "is_email_verified"}


@dataclass(frozen=True)
class AdminUserView:
    user: User
    profile: Profile
    trainer: TrainerProfile | None
    coach: CoachProfile | None


@dataclass(frozen=True)
class NewTrainer:
    email: str
    first_name: str
    last_name: str
    business_name: str
    slug: str
    timezone: str
    phone: str | None = None
    address: str | None = None
    website: str | None = None
    description: str | None = None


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
        forget_public_branding: Callable[[str], Awaitable[None]],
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
        self._forget_public_branding = forget_public_branding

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
            await invalidate_after_commit(self._cache.invalidate(user_id), user_count=1)
        return view

    async def provision_trainer(
        self, *, admin_id: UUID, data: NewTrainer, ctx: RequestContext
    ) -> tuple[User, TrainerProfile]:
        # Unusable random password (FR-020); hashed outside any transaction (argon2 is slow).
        password_hash = await self._hasher.hash(token_urlsafe(32))
        async with self._uow.begin():
            user = User(
                id=uuid7(),
                email=data.email,
                password_hash=password_hash,
                role=Role.TRAINER,
                status=UserStatus.PENDING,
                must_change_password=True,
            )
            trainer = TrainerProfile(
                user_id=user.id,
                business_name=data.business_name,
                slug=data.slug,
                address=data.address,
                website=data.website,
                description=data.description,
            )
            await self._users.add(
                user,
                Profile(
                    user_id=user.id,
                    first_name=data.first_name,
                    last_name=data.last_name,
                    timezone=data.timezone,
                    phone=data.phone,
                ),
            )
            self._admin.add_trainer_profile(trainer)
            # Duplicates surface here as IntegrityError and UnitOfWork translates the constraint
            # name to EMAIL_TAKEN / SLUG_TAKEN. No pre-check: it would race anyway.
            await self._admin.flush()
            await self._issue_invite(user.id)
            self._audit.record(
                "trainer.created",
                actor_user_id=admin_id,
                target_type="user",
                target_id=user.id,
                ctx=ctx,
            )
        return user, trainer

    async def resend_invite(self, *, admin_id: UUID, user_id: UUID, ctx: RequestContext) -> None:
        await self._limiter.hit(RESEND_INVITE_PER_TARGET, str(user_id))
        async with self._uow.begin():
            user = await self._users.get_for_update(user_id)
            if user is None:
                raise _not_found()
            if user.role is not Role.TRAINER or user.status is not UserStatus.PENDING:
                raise DomainError(
                    ErrorCode.INVALID_STATE_TRANSITION, "Only a pending trainer can be re-invited."
                )
            await self._issue_invite(user.id)
            self._audit.record(
                "trainer.invite_resent",
                actor_user_id=admin_id,
                target_type="user",
                target_id=user.id,
                ctx=ctx,
            )

    async def deactivate(
        self, *, admin_id: UUID, user_id: UUID, reason: str | None, ctx: RequestContext
    ) -> AdminUserView:
        return await self._set_active(admin_id, user_id, reason, ctx, activate=False)

    async def reactivate(
        self, *, admin_id: UUID, user_id: UUID, reason: str | None, ctx: RequestContext
    ) -> AdminUserView:
        return await self._set_active(admin_id, user_id, reason, ctx, activate=True)

    async def erase(
        self, *, admin_id: UUID, user_id: UUID, reason: str | None, ctx: RequestContext
    ) -> ErasureResult:
        return await self._erasure.erase(
            admin_id=admin_id, target_id=user_id, reason=reason, ctx=ctx
        )

    async def _set_active(
        self,
        admin_id: UUID,
        user_id: UUID,
        reason: str | None,
        ctx: RequestContext,
        *,
        activate: bool,
    ) -> AdminUserView:
        """Plan D-05 (revised): 404, 403, USER_ERASED, INVALID_STATE_TRANSITION, in that order."""
        async with self._uow.begin():
            user = await self._users.get_for_update(user_id)
            if user is None:
                raise _not_found()
            if user.role is Role.SUPER_ADMIN or user.id == admin_id:
                raise DomainError(ErrorCode.FORBIDDEN, "Operation not permitted.")
            if user.status is UserStatus.DELETED:
                raise DomainError(ErrorCode.USER_ERASED, "User was erased.")
            expected = UserStatus.INACTIVE if activate else UserStatus.ACTIVE
            if user.status is not expected:
                raise DomainError(
                    ErrorCode.INVALID_STATE_TRANSITION, f"User is {user.status.value}."
                )
            now = self._clock.now()
            previous_status = user.status
            user.status = UserStatus.ACTIVE if activate else UserStatus.INACTIVE
            change = UserStatusChange(
                id=uuid7(),
                user_id=user.id,
                actor_user_id=admin_id,
                from_status=previous_status,
                to_status=user.status,
                reason=reason,  # free text lives here, never in audit_log (D-10)
                occurred_at=now,
            )
            self._admin.add_status_change(change)
            if not activate:
                await self._refresh_tokens.revoke_user_families(user.id, now)
                await self._impersonations.close_for_targets([user.id], now, "deactivated")
            self._audit.record(
                "user.reactivated" if activate else "user.deactivated",
                actor_user_id=admin_id,
                target_type="user",
                target_id=user.id,
                metadata={
                    "status_change_id": str(change.id),
                    "reason_provided": "true" if reason else "false",
                },
                ctx=ctx,
            )
            affected = [user.id]
            is_trainer = user.role is Role.TRAINER
            if is_trainer:
                # After get_for_update on the trainer; R-02 FOR SHARE blocks new links until commit.
                affected += await self._tenancy.tenant_user_ids(user.id)
            view = await self._view(user)
        # After commit, so a concurrent reader cannot re-cache the old state (generation guard).
        await invalidate_after_commit(
            self._cache.invalidate_many(affected),
            user_count=len(affected),
            trainer_id=user_id if is_trainer else None,
        )
        if view.trainer is not None:  # the public branding answer depends on the status
            await self._forget_public_branding(view.trainer.slug)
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

    async def _issue_invite(self, user_id: UUID) -> None:
        await self._issuer.issue(
            user_id,
            OneTimeTokenPurpose.TRAINER_SETUP,
            timedelta(hours=self._settings.trainer_setup_ttl_hours),
            JobName.SEND_TRAINER_INVITE,
        )


def _not_found() -> DomainError:
    return DomainError(ErrorCode.NOT_FOUND, "User not found.")
