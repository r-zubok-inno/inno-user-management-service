from datetime import timedelta
from uuid import UUID

from src.core.context import RequestContext
from src.core.errors import DomainError, ErrorCode
from src.core.ports import Clock, JobName
from src.core.rate_limit import EMAIL_CHANGE_PER_USER, LOGIN_PER_USER, RateLimiter
from src.core.security import PasswordHasher, hash_token
from src.db.session import UnitOfWork
from src.models.enums import OneTimeTokenPurpose, UserStatus
from src.repositories.one_time_tokens import OneTimeTokenRepository
from src.repositories.players import PlayerRepository
from src.repositories.refresh_tokens import RefreshTokenRepository
from src.repositories.users import UserRepository
from src.services.audit import AuditService
from src.services.principal_cache import PrincipalCache, invalidate_after_commit
from src.services.token_issuer import OneTimeTokenIssuer

# Links mailed to the old address must stop working once the address changes.
_OLD_ADDRESS_PURPOSES = (OneTimeTokenPurpose.PASSWORD_RESET, OneTimeTokenPurpose.EMAIL_VERIFY)


class EmailChangeService:
    """Owns transactions. Row lock order is always user, then one-time token."""

    def __init__(
        self,
        *,
        uow: UnitOfWork,
        users: UserRepository,
        players: PlayerRepository,
        refresh_tokens: RefreshTokenRepository,
        one_time_tokens: OneTimeTokenRepository,
        issuer: OneTimeTokenIssuer,
        audit: AuditService,
        hasher: PasswordHasher,
        limiter: RateLimiter,
        principal_cache: PrincipalCache,
        clock: Clock,
        ttl: timedelta,
    ) -> None:
        self._uow = uow
        self._users = users
        self._players = players
        self._refresh_tokens = refresh_tokens
        self._otts = one_time_tokens
        self._issuer = issuer
        self._audit = audit
        self._hasher = hasher
        self._limiter = limiter
        self._cache = principal_cache
        self._clock = clock
        self._ttl = ttl

    async def request(
        self, *, user_id: UUID, new_email: str, current_password: str, ctx: RequestContext
    ) -> None:
        """No uniqueness check on purpose: a taken address must look like a free one."""
        await self._limiter.check(LOGIN_PER_USER, str(user_id))
        async with self._uow.begin():
            user = await self._users.get_by_id(user_id)
            is_child = await self._players.is_child_login(user_id)
        verified_hash = user.password_hash if user else ""
        if user is None or not await self._hasher.verify(verified_hash, current_password):
            await self._limiter.hit(LOGIN_PER_USER, str(user_id))  # only wrong guesses count
            raise _invalid_credentials()
        if is_child:
            raise DomainError(ErrorCode.CHILD_FORBIDDEN, "Child accounts cannot do this.")
        await self._limiter.hit(EMAIL_CHANGE_PER_USER, str(user_id))  # each call mails a stranger
        async with self._uow.begin():
            locked = await self._users.get_for_update(user_id)
            if locked is None or locked.status is not UserStatus.ACTIVE:
                raise DomainError(ErrorCode.UNAUTHENTICATED, "Authentication required.")
            if locked.password_hash != verified_hash:
                raise _invalid_credentials()
            if locked.email.casefold() == new_email.casefold():
                return
            await self._issuer.issue(
                user_id,
                OneTimeTokenPurpose.EMAIL_CHANGE,
                self._ttl,
                JobName.SEND_EMAIL_CHANGE,
                payload={"new_email": new_email},
            )
            self._audit.record(
                "user.email_change_requested",
                actor_user_id=user_id,
                target_type="user",
                target_id=user_id,
                ctx=ctx,
            )

    async def confirm(self, token: str, ctx: RequestContext) -> None:
        token_hash = hash_token(token)
        async with self._uow.begin():
            now = self._clock.now()
            found = await self._otts.find_open(token_hash, OneTimeTokenPurpose.EMAIL_CHANGE, now)
            user = await self._users.get_for_update(found.user_id) if found else None
            if user is None or user.status is not UserStatus.ACTIVE:
                raise _token_invalid()
            ott = await self._otts.consume(token_hash, OneTimeTokenPurpose.EMAIL_CHANGE, now)
            if ott is None or ott.payload is None:
                raise _token_invalid()
            # uq_users_email decides the race; UnitOfWork turns it into EMAIL_TAKEN.
            self._users.add_replaced_email(user.id, user.email, now)
            user.email = ott.payload["new_email"]
            user.is_email_verified = True
            for purpose in _OLD_ADDRESS_PURPOSES:
                await self._otts.supersede_open(user.id, purpose, now)
            await self._refresh_tokens.revoke_user_families(user.id, now)
            self._audit.record(
                "user.email_changed",
                actor_user_id=user.id,
                target_type="user",
                target_id=user.id,
                ctx=ctx,
            )
        await invalidate_after_commit(self._cache.invalidate(user.id), user_count=1)


def _invalid_credentials() -> DomainError:
    return DomainError(ErrorCode.INVALID_CREDENTIALS, "Invalid credentials.")


def _token_invalid() -> DomainError:
    return DomainError(ErrorCode.TOKEN_INVALID, "Token is invalid or expired.")
