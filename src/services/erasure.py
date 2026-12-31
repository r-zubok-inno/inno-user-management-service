from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date, datetime
from functools import partial
from re import IGNORECASE, escape, sub
from secrets import token_urlsafe
from uuid import UUID, uuid7

from src.core.config import Settings
from src.core.context import RequestContext
from src.core.errors import DomainError, ErrorCode
from src.core.ports import Clock, JobName, JobQueue
from src.core.security import PasswordHasher, erasure_email_hash
from src.db.session import UnitOfWork
from src.models.enums import Role, UserStatus
from src.models.identity import User, UserErasure
from src.models.profiles import PlayerProfile
from src.repositories.erasure import ErasureRepository
from src.repositories.impersonation import ImpersonationRepository
from src.repositories.refresh_tokens import RefreshTokenRepository
from src.repositories.tenancy import TenancyRepository
from src.repositories.users import UserRepository
from src.services.audit import AuditService
from src.services.principal_cache import PrincipalCache, invalidate_after_commit

_ERASED_FIRST_NAME = "Deleted"
_ERASED_LAST_NAME = "User"
_ERASED_PLAYER_NAME = "Deleted Player"
_ERASED_TRAINER_NAME = "Deleted Trainer"
_ERASED_EMAIL_MARK = "[erased email]"
_REASON_MAX_LENGTH = 500  # width of the reason columns; the mark can be longer than an address


@dataclass(frozen=True)
class ErasureResult:
    user_id: UUID
    erased_at: datetime
    legal_retention_until: date
    erased_dependent_count: int


class ErasureService:
    """GDPR erasure by in-place anonymisation (BR-011). Never deletes a users row."""

    def __init__(
        self,
        *,
        uow: UnitOfWork,
        users: UserRepository,
        erasure: ErasureRepository,
        refresh_tokens: RefreshTokenRepository,
        impersonations: ImpersonationRepository,
        tenancy: TenancyRepository,
        audit: AuditService,
        hasher: PasswordHasher,
        principal_cache: PrincipalCache,
        clock: Clock,
        settings: Settings,
        forget_public_branding: Callable[[str], Awaitable[None]],
        queue: JobQueue,
    ) -> None:
        self._uow = uow
        self._users = users
        self._erasure = erasure
        self._refresh_tokens = refresh_tokens
        self._impersonations = impersonations
        self._tenancy = tenancy
        self._audit = audit
        self._hasher = hasher
        self._cache = principal_cache
        self._clock = clock
        self._settings = settings
        self._forget_public_branding = forget_public_branding
        self._queue = queue

    async def erase(
        self, *, admin_id: UUID, target_id: UUID, reason: str | None, ctx: RequestContext
    ) -> ErasureResult:
        """Check order (R-02): 404, 403 (admin or self), ALREADY_ERASED, TENANT_NOT_EMPTY
        (trainer). A child login is erased with the dependent profile it signs in to (01.13#1).
        """
        # One unusable random password for everything erased here; hashed outside the transaction.
        unusable_hash = await self._hasher.hash(token_urlsafe(32))
        async with self._uow.begin():
            await self._erasure.lock_erasures()  # before any row lock
            now = self._clock.now()
            # Parent row first, the order of profile delete and approvals: no deadlock.
            parent_id = await self._erasure.parent_of_child_login(target_id)
            if parent_id is not None:
                await self._users.get_for_update(parent_id)
            target = await self._users.get_for_update(target_id)  # lock BEFORE counting (R-02)
            if target is None:
                raise DomainError(ErrorCode.NOT_FOUND, "User not found.")
            if target.role is Role.SUPER_ADMIN or target.id == admin_id:
                raise DomainError(ErrorCode.FORBIDDEN, "Operation not permitted.")
            if target.status is UserStatus.DELETED:
                raise DomainError(ErrorCode.ALREADY_ERASED, "User was already erased.")
            if target.role is Role.TRAINER:
                occupancy = await self._tenancy.trainer_occupancy(target.id, now=now)
                if not occupancy.is_empty:
                    raise DomainError(
                        ErrorCode.TENANT_NOT_EMPTY,
                        "Trainer still has active players, coaches or share links.",
                        details=occupancy.as_error_details(),
                    )
            owned = await self._erasure.owned_profiles(target.id)
            profiles = [*owned, *await self._erasure.child_login_profiles(target.id)]
            users = [target, *await self._child_logins(owned)]
            user_ids = [user.id for user in users]
            # Invites and other users' tokens go before `users.email` is overwritten, so a
            # concurrent email change confirm cannot deadlock with this transaction.
            owners = await self._address_owners(users)
            addresses = list(owners)
            for address, owner_id in owners.items():
                if not await self._erasure.is_email_held_by_others(address, user_ids):
                    await self._erasure.replace_share_link_email(
                        address, _placeholder_email(owner_id)
                    )
            await self._erasure.cancel_email_changes_to(addresses, now)
            redacted = None if reason is None else _redact_emails(reason, addresses)
            ledger_ids: dict[UUID, UUID] = {}
            for user in users:
                ledger_ids[user.id] = await self._anonymise_user(
                    user, admin_id, redacted, unusable_hash, now
                )
            await self._erasure.rewrite_reasons(
                addresses, partial(_redact_emails, emails=addresses)
            )
            await self._erasure.delete_email_history(user_ids)
            old_slug = await self._anonymise_roles(target, profiles)
            await self._impersonations.close_for_targets(user_ids, now, "erased")
            await self._erasure.purge_tokens(user_ids, now)
            await self._erasure.scrub_reasons(user_ids)  # D-10
            await self._erasure.scrub_approvals(user_ids, [p.id for p in profiles])
            await self._erasure.delete_availability([p.id for p in profiles], user_ids)
            await self._erasure.delete_payment_methods(user_ids)
            dependents = sum(1 for profile in owned if profile.is_dependent)
            self._audit.record(
                "user.erased",
                actor_user_id=admin_id,
                target_type="user",
                target_id=target.id,
                metadata={
                    "role": target.role.value,
                    "erased_dependent_count": str(dependents),
                    "erasure_id": str(
                        ledger_ids[target.id]
                    ),  # reason text stays in user_erasures (D-10)
                    "reason_provided": "true" if reason else "false",
                },
                ctx=ctx,
            )
            for user_id in user_ids:
                self._queue.enqueue_after_commit(
                    JobName.PURGE_ERASED_OBJECTS,
                    job_id=f"{JobName.PURGE_ERASED_OBJECTS.value}:{user_id}",
                    user_id=str(user_id),
                )
        cached = user_ids if parent_id is None else [*user_ids, parent_id]
        await invalidate_after_commit(self._cache.invalidate_many(cached), user_count=len(cached))
        if old_slug is not None:
            await self._forget_public_branding(old_slug)
        return ErasureResult(
            user_id=target.id,
            erased_at=now,
            legal_retention_until=add_years(now.date(), self._settings.erasure_retention_years),
            erased_dependent_count=dependents,
        )

    async def _child_logins(self, profiles: list[PlayerProfile]) -> list[User]:
        children: list[User] = []
        for profile in profiles:
            if profile.login_user_id is None:
                continue
            child = await self._users.get_for_update(profile.login_user_id)
            if child is not None and child.status is not UserStatus.DELETED:
                children.append(child)
        return children

    async def _address_owners(self, users: list[User]) -> dict[str, UUID]:
        """Every known address of the erased users, as stored, mapped to its owner.

        Case is not folded here: only the database decides which spellings are one address.
        Current addresses come first, so their owner wins the invite of a shared address.
        """
        owners = {user.email: user.id for user in users}
        for user in users:
            for email in await self._erasure.earlier_emails(user.id):
                owners.setdefault(email, user.id)
        return owners

    async def _anonymise_user(
        self, user: User, admin_id: UUID, reason: str | None, unusable_hash: str, now: datetime
    ) -> UUID:
        """Returns the id of the retention-ledger row written for this user."""
        original_email = user.email
        placeholder = _placeholder_email(user.id)
        ledger_id = uuid7()
        self._erasure.add_ledger_row(
            UserErasure(
                id=ledger_id,
                original_user_id=user.id,
                original_email_hash=erasure_email_hash(
                    original_email, self._settings.hash_salt.get_secret_value()
                ),
                erased_by=admin_id,
                reason=reason,
                erased_at=now,
                legal_retention_until=add_years(now.date(), self._settings.erasure_retention_years),
            )
        )
        user.email = placeholder
        user.username = None
        user.password_hash = unusable_hash
        user.status = UserStatus.DELETED
        user.deleted_at = now
        user.is_email_verified = False
        user.must_change_password = False
        profile = await self._users.get_profile(user.id)
        if profile is not None:
            profile.first_name = _ERASED_FIRST_NAME
            profile.last_name = _ERASED_LAST_NAME
            profile.phone = None
            profile.school = None
            profile.avatar_key = None  # object deleted by purge_erased_objects (D-07)
        await self._refresh_tokens.revoke_user_families(user.id, now)
        return ledger_id

    async def _anonymise_roles(self, target: User, profiles: list[PlayerProfile]) -> str | None:
        """Returns the public slug an erased trainer gave up."""
        old_slug: str | None = None
        for player in profiles:
            player.display_name = _ERASED_PLAYER_NAME
            player.birth_date = None
            player.gender = None
            player.skill_level = None
            player.school = None
            player.jersey_number = None
            player.emergency_contact = None
            player.is_active = False
        if profiles:
            await self._erasure.deactivate_links([player.id for player in profiles])
        if target.role is Role.TRAINER:
            trainer = await self._erasure.trainer_profile(target.id)
            if trainer is not None:
                old_slug = trainer.slug
                trainer.business_name = _ERASED_TRAINER_NAME
                trainer.slug = f"deleted-{target.id.hex}"  # frees the public slug
                trainer.logo_key = None
                trainer.primary_colour = None
                trainer.secondary_colour = None
                trainer.address = None
                trainer.website = None
                trainer.description = None
        if target.role is Role.COACH:
            for coach in await self._erasure.coach_profiles(target.id):
                coach.bio = None
                coach.credentials = None
                coach.certifications = []
                coach.is_public = False
                coach.is_active = False
        return old_slug


def add_years(day: date, years: int) -> date:
    try:
        return day.replace(year=day.year + years)
    except ValueError:  # 29 February into a non-leap year
        return day.replace(year=day.year + years, day=28)


def _placeholder_email(user_id: UUID) -> str:
    return f"erased+{user_id}@invalid"


def _redact_emails(text: str, emails: list[str]) -> str:
    """Whole addresses only: erasing `ann@` must not cut `joann@` in half."""
    for email in sorted(emails, key=len, reverse=True):
        pattern = rf"(?<![\w+-])(?<!\w\.){escape(email)}(?!\w|-\w|\.\w)"
        text = sub(pattern, _ERASED_EMAIL_MARK, text, flags=IGNORECASE)
    return text[:_REASON_MAX_LENGTH]
