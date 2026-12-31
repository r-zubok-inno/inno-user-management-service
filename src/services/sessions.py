from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID, uuid4, uuid7

from src.core.context import RequestContext
from src.core.ports import Clock
from src.core.security import (
    AccessTokenCodec,
    decrypt_grace,
    encrypt_grace,
    generate_opaque_token,
    hash_token,
)
from src.models.identity import RefreshToken, User
from src.repositories.refresh_tokens import RefreshTokenRepository
from src.services.audit import AuditService

RefreshGuard = Callable[[RefreshToken], Awaitable[bool]]


@dataclass(frozen=True)
class IssuedTokens:
    access_token: str
    refresh_token: str
    expires_in: int
    trainer_id: UUID | None
    act_user_id: UUID | None = None  # set only for impersonation families


@dataclass(frozen=True)
class Rotated:
    user_id: UUID
    family_id: UUID
    trainer_id: UUID | None
    refresh_token: str
    previous_trainer_id: UUID | None
    act_user_id: UUID | None = None
    expires_at: datetime | None = None  # set only for impersonation families


@dataclass(frozen=True)
class Replayed:
    user_id: UUID
    family_id: UUID
    trainer_id: UUID | None
    refresh_token: str
    act_user_id: UUID | None = None
    expires_at: datetime | None = None


@dataclass(frozen=True)
class RotationInvalid:
    pass


@dataclass(frozen=True)
class RotationReuse:
    user_id: UUID


RotationOutcome = Rotated | Replayed | RotationInvalid | RotationReuse


class SessionService:
    """Refresh-token lifecycle. Never opens a transaction; the caller owns it."""

    def __init__(
        self,
        *,
        tokens: RefreshTokenRepository,
        audit: AuditService,
        codec: AccessTokenCodec,
        clock: Clock,
        refresh_ttl: timedelta,
        grace: timedelta,
    ) -> None:
        self._tokens = tokens
        self._audit = audit
        self._codec = codec
        self._clock = clock
        self._refresh_ttl = refresh_ttl
        self._grace = grace

    async def issue_pair(
        self,
        user: User,
        *,
        trainer_id: UUID | None,
        ctx: RequestContext,
        family_id: UUID | None = None,
        act_user_id: UUID | None = None,
        expires_at: datetime | None = None,
    ) -> IssuedTokens:
        family = family_id or uuid4()
        _, plaintext = self._new_refresh_row(
            user.id, family, trainer_id, ctx, act_user_id=act_user_id, expires_at=expires_at
        )
        await self._tokens.flush()
        return self.access_for(
            user,
            family_id=family,
            trainer_id=trainer_id,
            refresh_token=plaintext,
            act_user_id=act_user_id,
            expires_at=expires_at,
        )

    def access_for(
        self,
        user: User,
        *,
        family_id: UUID,
        trainer_id: UUID | None,
        refresh_token: str,
        act_user_id: UUID | None = None,
        expires_at: datetime | None = None,
    ) -> IssuedTokens:
        access = self._codec.issue(
            user_id=user.id,
            role=user.role,
            trainer_id=trainer_id,
            family_id=family_id,
            act=act_user_id,
            expires_at=expires_at,
        )
        return IssuedTokens(
            access,
            refresh_token,
            self._codec.ttl_seconds(expires_at),
            trainer_id,
            act_user_id,
        )

    async def rotate(
        self,
        presented: str,
        *,
        ctx: RequestContext,
        guard: RefreshGuard,
        family_id: UUID | None = None,
        switch_to: UUID | None = None,
    ) -> RotationOutcome:
        """`family_id` pins the token to the caller's session; `switch_to` re-targets the tenant."""
        now = self._clock.now()
        row = await self._tokens.get_by_hash_for_update(hash_token(presented))
        is_foreign_family = row is not None and family_id is not None and row.family_id != family_id
        if row is None or row.revoked_at is not None or row.expires_at <= now or is_foreign_family:
            return RotationInvalid()
        if row.consumed_at is not None:
            return await self._handle_consumed(row, presented, now, ctx, guard)
        if not await guard(row):
            return RotationInvalid()
        trainer_id = switch_to if switch_to is not None else row.trainer_id
        impersonating = row.act_user_id is not None
        successor_id, successor_plaintext = self._new_refresh_row(
            row.user_id,
            row.family_id,
            trainer_id,
            ctx,
            act_user_id=row.act_user_id,
            expires_at=row.expires_at if impersonating else None,  # a session never extends itself
        )
        await self._tokens.flush()
        row.consumed_at = now
        row.successor_id = successor_id
        row.grace_ciphertext = encrypt_grace(presented, successor_plaintext)
        return Rotated(
            user_id=row.user_id,
            family_id=row.family_id,
            trainer_id=trainer_id,
            refresh_token=successor_plaintext,
            previous_trainer_id=row.trainer_id,
            act_user_id=row.act_user_id,
            expires_at=row.expires_at if impersonating else None,
        )

    async def revoke_family(self, family_id: UUID) -> None:
        await self._tokens.revoke_family(family_id, self._clock.now())

    async def _handle_consumed(
        self,
        row: RefreshToken,
        presented: str,
        now: datetime,
        ctx: RequestContext,
        guard: RefreshGuard,
    ) -> RotationOutcome:
        replay = await self._try_replay(row, presented, now)
        if replay is not None:
            replayed, successor = replay
            if await guard(successor):
                return replayed
            # A legitimate retry the guard refuses (user disabled, link removed) is not theft:
            # revoke, but do not raise a reuse signal for security monitoring.
            await self._tokens.revoke_family(row.family_id, now)
            return RotationInvalid()
        await self._tokens.revoke_family(row.family_id, now)
        self._audit.record(
            "refresh.reuse_detected",
            actor_user_id=row.user_id,
            act_user_id=row.act_user_id,
            target_type="refresh_family",
            target_id=row.family_id,
            ctx=ctx,
        )
        return RotationReuse(row.user_id)

    async def _try_replay(
        self, row: RefreshToken, presented: str, now: datetime
    ) -> tuple[Replayed, RefreshToken] | None:
        if (
            row.consumed_at is None
            or now - row.consumed_at > self._grace
            or row.grace_ciphertext is None
            or row.successor_id is None
        ):
            return None
        successor = await self._tokens.get_by_id(row.successor_id)
        plaintext = decrypt_grace(presented, row.grace_ciphertext)
        if (
            successor is None
            or plaintext is None
            or successor.consumed_at is not None
            or successor.revoked_at is not None
            or successor.expires_at <= now
        ):
            return None
        replayed = Replayed(
            row.user_id,
            row.family_id,
            successor.trainer_id,
            plaintext,
            act_user_id=successor.act_user_id,
            expires_at=successor.expires_at if successor.act_user_id is not None else None,
        )
        return replayed, successor

    def _new_refresh_row(
        self,
        user_id: UUID,
        family_id: UUID,
        trainer_id: UUID | None,
        ctx: RequestContext,
        *,
        act_user_id: UUID | None = None,
        expires_at: datetime | None = None,
    ) -> tuple[UUID, str]:
        plaintext = generate_opaque_token()
        token_id = uuid7()
        self._tokens.add(
            RefreshToken(
                id=token_id,
                user_id=user_id,
                family_id=family_id,
                trainer_id=trainer_id,
                act_user_id=act_user_id,
                token_hash=hash_token(plaintext),
                expires_at=expires_at or self._clock.now() + self._refresh_ttl,
                ip_hash=ctx.ip_hash,
                ua_hash=ctx.ua_hash,
            )
        )
        return token_id, plaintext
