from collections.abc import Mapping
from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID

from src.core.config import Settings
from src.core.context import RequestContext
from src.core.errors import DomainError, ErrorCode
from src.core.ports import Clock, JobName
from src.core.rate_limit import (
    LOGIN_PER_IDENTIFIER,
    LOGIN_PER_IP,
    LOGIN_PER_USER,
    PASSWORD_RESET_PER_EMAIL,
    VERIFY_RESEND_PER_USER,
    RateLimiter,
)
from src.core.security import PasswordHasher, hash_token
from src.core.synthetic_email import is_synthetic_email
from src.db.session import UnitOfWork
from src.models.enums import OneTimeTokenPurpose, UserStatus
from src.models.identity import RefreshToken, User
from src.repositories.impersonation import ImpersonationRepository
from src.repositories.one_time_tokens import OneTimeTokenRepository
from src.repositories.refresh_tokens import RefreshTokenRepository
from src.repositories.users import UserRepository
from src.services.audit import IMPERSONATION_REQUEST_ACTION, AuditService
from src.services.principal_cache import PrincipalCache
from src.services.sessions import (
    IssuedTokens,
    Rotated,
    RotationInvalid,
    RotationReuse,
    SessionService,
)
from src.services.tenancy import TenantContextService
from src.services.token_issuer import OneTimeTokenIssuer


@dataclass(frozen=True)
class AuthResult:
    user: User
    tokens: IssuedTokens


class AuthService:
    """Entrypoint service: owns transactions. Collaborators never begin one."""

    def __init__(
        self,
        *,
        uow: UnitOfWork,
        issuer: OneTimeTokenIssuer,
        users: UserRepository,
        refresh_tokens: RefreshTokenRepository,
        one_time_tokens: OneTimeTokenRepository,
        impersonations: ImpersonationRepository,
        audit: AuditService,
        sessions: SessionService,
        tenancy: TenantContextService,
        hasher: PasswordHasher,
        limiter: RateLimiter,
        principal_cache: PrincipalCache,
        clock: Clock,
        settings: Settings,
    ) -> None:
        self._uow = uow
        self._issuer = issuer
        self._users = users
        self._refresh_tokens = refresh_tokens
        self._otts = one_time_tokens
        self._impersonations = impersonations
        self._audit = audit
        self._sessions = sessions
        self._tenancy = tenancy
        self._hasher = hasher
        self._limiter = limiter
        self._cache = principal_cache
        self._clock = clock
        self._settings = settings

    async def login(self, identifier: str, password: str, ctx: RequestContext) -> AuthResult:
        await self._limiter.hit(LOGIN_PER_IP, ctx.ip)
        await self._limiter.hit(LOGIN_PER_IDENTIFIER, identifier)
        async with self._uow.begin():
            user = await self._users.find_by_login(identifier)
        # Copied now: the locked re-read below refreshes this same ORM object in place.
        verified_hash = user.password_hash if user else None
        password_ok = await self._verify_or_dummy(user, password)  # outside any transaction
        if user is None or not password_ok or user.status is not UserStatus.ACTIVE:
            await self._record_login_failure(user, password_ok, ctx)
            raise DomainError(ErrorCode.INVALID_CREDENTIALS, "Invalid credentials.")
        async with self._uow.begin():
            # Status or password may have changed while the password was being verified.
            locked = await self._users.get_for_update(user.id)
            if locked is not None and locked.status is UserStatus.ACTIVE:
                if locked.password_hash == verified_hash:
                    locked.last_login_at = self._clock.now()
                    trainer_id = await self._tenancy.default_trainer_id(locked)
                    tokens = await self._sessions.issue_pair(locked, trainer_id=trainer_id, ctx=ctx)
                    self._audit.record(
                        "auth.login_succeeded",
                        actor_user_id=locked.id,
                        target_type="user",
                        target_id=locked.id,
                        ctx=ctx,
                    )
                    return AuthResult(locked, tokens)
                # Only an active account: erasure replaces the hash too, and is not a wrong guess.
                password_ok = False
        await self._record_login_failure(user, password_ok, ctx)
        raise DomainError(ErrorCode.INVALID_CREDENTIALS, "Invalid credentials.")

    async def refresh(
        self, presented: str, ctx: RequestContext, *, request_metadata: Mapping[str, str]
    ) -> IssuedTokens:
        async with self._uow.begin():
            result = await self._refresh_in_transaction(presented, ctx, request_metadata)
        # Raise only after commit, otherwise the family revocation would roll back.
        if isinstance(result, DomainError):
            raise result
        return result

    async def logout(self, user_id: UUID, presented: str, ctx: RequestContext) -> None:
        async with self._uow.begin():
            row = await self._refresh_tokens.get_by_hash(hash_token(presented))
            if row is not None and row.user_id == user_id:
                await self._sessions.revoke_family(row.family_id)
                self._audit.record(
                    "auth.logout",
                    actor_user_id=user_id,
                    target_type="refresh_family",
                    target_id=row.family_id,
                    ctx=ctx,
                )

    async def switch_context(
        self,
        *,
        user_id: UUID,
        family_id: UUID,
        presented: str,
        trainer_id: UUID,
        ctx: RequestContext,
    ) -> IssuedTokens:
        async with self._uow.begin():
            result = await self._switch_in_transaction(
                user_id, family_id, presented, trainer_id, ctx
            )
        # Raise only after commit so a reuse-triggered family revocation is persisted.
        if isinstance(result, DomainError):
            raise result
        return result

    async def request_password_reset(self, email: str) -> None:
        """Always succeeds from the caller's view. Decision A10: unknown emails skip two INSERTs."""
        await self._limiter.hit(PASSWORD_RESET_PER_EMAIL, email)
        async with self._uow.begin():
            found = await self._users.find_by_email(email)
            # Lock order user -> token: the insert below also needs a lock on the user row.
            user = await self._users.get_for_update(found.id) if found else None
            if user is None or user.status is not UserStatus.ACTIVE:
                return
            if not await self._users.has_email(user.id, email):
                return  # the address changed while we waited for the lock
            await self._issuer.issue(
                user.id,
                OneTimeTokenPurpose.PASSWORD_RESET,
                timedelta(minutes=self._settings.password_reset_ttl_minutes),
                JobName.SEND_PASSWORD_RESET,
            )

    async def confirm_password_reset(self, token: str, new_password: str) -> None:
        new_hash = await self._prepare_password(
            token, OneTimeTokenPurpose.PASSWORD_RESET, new_password
        )
        async with self._uow.begin():
            user = await self._consume_locking_owner(token, OneTimeTokenPurpose.PASSWORD_RESET)
            now = self._clock.now()
            user.password_hash = new_hash
            user.must_change_password = False
            await self._otts.supersede_open(user.id, OneTimeTokenPurpose.EMAIL_CHANGE, now)
            await self._refresh_tokens.revoke_user_families(user.id, now)
            self._audit.record(
                "user.password_reset", actor_user_id=user.id, target_type="user", target_id=user.id
            )
        await self._cache.invalidate(user.id)

    async def verify_email(self, token: str) -> None:
        async with self._uow.begin():
            user = await self._consume_locking_owner(token, OneTimeTokenPurpose.EMAIL_VERIFY)
            user.is_email_verified = True
        await self._cache.invalidate(user.id)

    async def resend_verification(self, user_id: UUID) -> None:
        await self._limiter.hit(VERIFY_RESEND_PER_USER, str(user_id))
        async with self._uow.begin():
            user = await self._users.get_for_update(user_id)  # lock order user -> token
            if user is None or user.is_email_verified or is_synthetic_email(user.email):
                return  # nothing to verify or no mailbox: still 202, nothing sent
            await self._issuer.issue(
                user.id,
                OneTimeTokenPurpose.EMAIL_VERIFY,
                timedelta(hours=self._settings.email_verify_ttl_hours),
                JobName.SEND_VERIFICATION_EMAIL,
            )

    async def setup(self, token: str, new_password: str, ctx: RequestContext) -> AuthResult:
        new_hash = await self._prepare_password(
            token, OneTimeTokenPurpose.TRAINER_SETUP, new_password
        )
        async with self._uow.begin():
            now = self._clock.now()
            ott = await self._otts.consume(
                hash_token(token), OneTimeTokenPurpose.TRAINER_SETUP, now
            )
            user = await self._users.get_for_update(ott.user_id) if ott else None
            if user is None or user.status not in (UserStatus.PENDING, UserStatus.ACTIVE):
                raise _token_invalid()
            user.password_hash = new_hash
            user.is_email_verified = True
            user.must_change_password = False
            user.status = UserStatus.ACTIVE
            trainer_id = await self._tenancy.default_trainer_id(user)
            tokens = await self._sessions.issue_pair(user, trainer_id=trainer_id, ctx=ctx)
            self._audit.record(
                "trainer.setup_completed",
                actor_user_id=user.id,
                target_type="user",
                target_id=user.id,
                ctx=ctx,
            )
        await self._cache.invalidate(user.id)
        return AuthResult(user, tokens)

    async def change_password(
        self, *, user_id: UUID, family_id: UUID, current_password: str, new_password: str
    ) -> None:
        await self._limiter.check(LOGIN_PER_USER, str(user_id))
        async with self._uow.begin():
            user = await self._users.get_by_id(user_id)
        verified_hash = user.password_hash if user else ""
        if user is None or not await self._hasher.verify(verified_hash, current_password):
            await self._limiter.hit(LOGIN_PER_USER, str(user_id))  # only wrong guesses count: 5/min
            raise DomainError(ErrorCode.INVALID_CREDENTIALS, "Invalid credentials.")
        await self._hasher.validate_policy(new_password, user_inputs=[user.email])
        new_hash = await self._hasher.hash(new_password)
        async with self._uow.begin():
            locked = await self._users.get_for_update(user_id)
            if locked is None or locked.status is not UserStatus.ACTIVE:
                raise DomainError(ErrorCode.UNAUTHENTICATED, "Authentication required.")
            if locked.password_hash != verified_hash:  # replaced while the new one was hashed
                raise DomainError(ErrorCode.INVALID_CREDENTIALS, "Invalid credentials.")
            locked.password_hash = new_hash
            locked.must_change_password = False
            await self._refresh_tokens.revoke_user_families(
                user_id, self._clock.now(), except_family_id=family_id
            )
            await self._otts.supersede_open(
                user_id, OneTimeTokenPurpose.EMAIL_CHANGE, self._clock.now()
            )
            self._audit.record(
                "user.password_changed",
                actor_user_id=user_id,
                target_type="user",
                target_id=user_id,
            )
        await self._cache.invalidate(user_id)

    async def _switch_in_transaction(
        self, user_id: UUID, family_id: UUID, presented: str, trainer_id: UUID, ctx: RequestContext
    ) -> IssuedTokens | DomainError:
        user = await self._users.get_by_id(user_id)
        if user is None or user.status is not UserStatus.ACTIVE:
            return DomainError(ErrorCode.UNAUTHENTICATED, "Authentication required.")
        if not await self._tenancy.is_valid(user, trainer_id):
            return DomainError(ErrorCode.CONTEXT_NOT_LINKED, "No active link to this trainer.")

        # The link was validated above, in this same transaction, so the guard has nothing to add.
        outcome = await self._sessions.rotate(
            presented, ctx=ctx, guard=_allow_switch, family_id=family_id, switch_to=trainer_id
        )
        if isinstance(outcome, RotationReuse):
            return DomainError(ErrorCode.REFRESH_REUSE_DETECTED, "Session revoked. Sign in again.")
        # A replay that holds a different tenant is a different request, not a retry.
        if isinstance(outcome, RotationInvalid) or outcome.trainer_id != trainer_id:
            return DomainError(ErrorCode.REFRESH_INVALID, "Invalid refresh token.")
        # A replay is a retry, and a switch to the tenant already in use changes nothing: no audit.
        if isinstance(outcome, Rotated) and outcome.previous_trainer_id != trainer_id:
            previous = outcome.previous_trainer_id
            self._audit.record(
                "auth.context_switched",
                actor_user_id=user.id,
                target_type="refresh_family",
                target_id=outcome.family_id,
                metadata={
                    "from": str(previous) if previous is not None else None,
                    "to": str(outcome.trainer_id),
                },
                ctx=ctx,
            )
        return self._sessions.access_for(
            user,
            family_id=outcome.family_id,
            trainer_id=outcome.trainer_id,
            refresh_token=outcome.refresh_token,
            act_user_id=outcome.act_user_id,
            expires_at=outcome.expires_at,
        )

    async def _refresh_in_transaction(
        self, presented: str, ctx: RequestContext, request_metadata: Mapping[str, str]
    ) -> IssuedTokens | DomainError:
        outcome = await self._sessions.rotate(presented, ctx=ctx, guard=self._may_refresh)
        if isinstance(outcome, RotationInvalid):
            return DomainError(ErrorCode.REFRESH_INVALID, "Invalid refresh token.")
        if isinstance(outcome, RotationReuse):
            return DomainError(ErrorCode.REFRESH_REUSE_DETECTED, "Session revoked. Sign in again.")
        user = await self._users.get_by_id(outcome.user_id)
        if user is None:
            return DomainError(ErrorCode.REFRESH_INVALID, "Invalid refresh token.")
        # No access token here, so the audit middleware cannot see this request (01.07#5).
        if outcome.act_user_id is not None:
            self._audit.record(
                IMPERSONATION_REQUEST_ACTION,
                actor_user_id=user.id,
                act_user_id=outcome.act_user_id,
                target_type="user",
                target_id=user.id,
                metadata=request_metadata,
                ctx=ctx,
            )
        return self._sessions.access_for(
            user,
            family_id=outcome.family_id,
            trainer_id=outcome.trainer_id,
            refresh_token=outcome.refresh_token,
            act_user_id=outcome.act_user_id,
            expires_at=outcome.expires_at,
        )

    async def _may_refresh(self, token: RefreshToken) -> bool:
        """Checked before a token is consumed, so a refused refresh leaves it usable."""
        user = await self._users.get_by_id(token.user_id)
        if (
            user is None
            or user.status is not UserStatus.ACTIVE
            or not await self._tenancy.is_valid(user, token.trainer_id)
        ):
            return False
        if token.act_user_id is None:
            return True
        session = await self._impersonations.get_open(
            family_id=token.family_id,
            admin_user_id=token.act_user_id,
            target_user_id=token.user_id,
            now=self._clock.now(),
        )
        return session is not None

    async def _consume_locking_owner(self, token: str, purpose: OneTimeTokenPurpose) -> User:
        """Lock order user -> token, shared with email change. Call inside a transaction."""
        now = self._clock.now()
        token_hash = hash_token(token)
        found = await self._otts.find_open(token_hash, purpose, now)
        user = await self._users.get_for_update(found.user_id) if found else None
        if user is None or user.status is not UserStatus.ACTIVE:
            raise _token_invalid()
        if await self._otts.consume(token_hash, purpose, now) is None:
            raise _token_invalid()
        return user

    async def _prepare_password(
        self, token: str, purpose: OneTimeTokenPurpose, new_password: str
    ) -> str:
        """Policy check aware of the token owner's email, then hash, both outside a transaction.

        The lookup does not consume the token; `consume` in the caller stays authoritative.
        """
        async with self._uow.begin():
            ott = await self._otts.find_open(hash_token(token), purpose, self._clock.now())
            owner = await self._users.get_by_id(ott.user_id) if ott else None
        if owner is None:
            raise _token_invalid()
        await self._hasher.validate_policy(new_password, user_inputs=[owner.email])
        return await self._hasher.hash(new_password)

    async def _record_login_failure(
        self, user: User | None, password_ok: bool, ctx: RequestContext
    ) -> None:
        """Own transaction: the caller raises afterwards, which must not roll the audit back."""
        if user is None:
            reason = "unknown_account"
        elif not password_ok:
            reason = "bad_password"
        else:
            reason = "inactive_account"
        async with self._uow.begin():
            self._audit.record(
                "auth.login_failed",
                actor_user_id=user.id if user else None,
                target_type="user",
                target_id=user.id if user else None,
                metadata={"reason": reason},
                ctx=ctx,
            )

    async def _verify_or_dummy(self, user: User | None, password: str) -> bool:
        if user is None:
            await self._hasher.dummy_verify(password)
            return False
        return await self._hasher.verify(user.password_hash, password)


async def _allow_switch(_successor: RefreshToken) -> bool:
    """Guard for a switch; receives the successor on a grace replay. Link already validated."""
    return True


def _token_invalid() -> DomainError:
    return DomainError(ErrorCode.TOKEN_INVALID, "Token is invalid or expired.")
