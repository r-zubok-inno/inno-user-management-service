from collections.abc import Awaitable, Sequence
from dataclasses import dataclass
from itertools import batched
from json import dumps, loads
from typing import cast
from uuid import UUID

from redis.asyncio import Redis
from redis.exceptions import RedisError, WatchError
from structlog import get_logger

from src.models.enums import Role, UserStatus


@dataclass(frozen=True)
class PrincipalState:
    role: Role
    # Not read: `get_principal` queries status each request. Kept in the payload because
    # instances of the previous release require the key during a rolling deploy.
    status: UserStatus
    must_change_password: bool
    email_verified: bool
    context_valid: bool


_GENERATION_TTL_SECONDS = 3600  # far longer than any read transaction that holds a generation
_INVALIDATE_CHUNK_SIZE = 500
_logger = get_logger(__name__)


class PrincipalCache:
    """One hash per user (decision A4): HSET per tenant context, DEL drops them all.

    Every invalidation also bumps a per-user generation. A reader takes the generation before it
    loads from the database and `set` is refused if it moved, so a stale read that raced a writer
    can never be written back after the invalidation.
    """

    def __init__(self, redis: Redis, *, ttl_seconds: int) -> None:
        self._redis = redis
        self._ttl = ttl_seconds

    async def get(self, user_id: UUID, trainer_id: UUID | None) -> PrincipalState | None:
        # redis-py types sync and async calls as one union; narrow to the awaitable.
        pending = cast("Awaitable[str | None]", self._redis.hget(_key(user_id), _field(trainer_id)))
        raw = await pending
        if raw is None:
            return None
        fields = loads(raw)
        return PrincipalState(
            Role(fields["role"]),
            UserStatus(fields["status"]),
            bool(fields["must_change_password"]),
            bool(fields["email_verified"]),
            bool(fields["context_valid"]),
        )

    async def generation(self, user_id: UUID) -> int:
        pending = cast("Awaitable[str | None]", self._redis.get(_generation_key(user_id)))
        raw = await pending
        return int(raw) if raw is not None else 0

    async def set(
        self, user_id: UUID, trainer_id: UUID | None, state: PrincipalState, *, generation: int
    ) -> bool:
        """Store `state` only if no invalidation happened since `generation` was read."""
        payload = dumps(
            {
                "role": state.role.value,
                "status": state.status.value,
                "must_change_password": state.must_change_password,
                "email_verified": state.email_verified,
                "context_valid": state.context_valid,
            }
        )
        async with self._redis.pipeline(transaction=True) as pipeline:
            try:
                await pipeline.watch(_generation_key(user_id))
                if await self.generation(user_id) != generation:
                    return False
                pipeline.multi()  # type: ignore[no-untyped-call]
                pipeline.hset(_key(user_id), _field(trainer_id), payload)
                pipeline.expire(_key(user_id), self._ttl)
                await pipeline.execute()
            except WatchError:
                return False
        return True

    async def invalidate(self, user_id: UUID) -> None:
        async with self._redis.pipeline(transaction=True) as pipeline:
            pipeline.incr(_generation_key(user_id))
            pipeline.expire(_generation_key(user_id), _GENERATION_TTL_SECONDS)
            pipeline.delete(_key(user_id))
            await pipeline.execute()

    async def invalidate_many(self, user_ids: Sequence[UUID]) -> None:
        """One MULTI pipeline per chunk; per user the order INCR, EXPIRE, DEL is kept."""
        for chunk in batched(dict.fromkeys(user_ids), _INVALIDATE_CHUNK_SIZE, strict=False):
            async with self._redis.pipeline(transaction=True) as pipeline:
                for user_id in chunk:
                    pipeline.incr(_generation_key(user_id))
                    pipeline.expire(_generation_key(user_id), _GENERATION_TTL_SECONDS)
                    pipeline.delete(_key(user_id))
                await pipeline.execute()


async def invalidate_after_commit(
    invalidation: Awaitable[None], *, user_count: int, trainer_id: UUID | None = None
) -> None:
    """Best effort (D-08): a committed change must not become a 500. The TTL bounds staleness."""
    try:
        await invalidation
    except RedisError:
        _logger.warning(
            "principal_cache.invalidate_failed",
            user_count=user_count,
            trainer_id=str(trainer_id) if trainer_id else None,
        )


def _key(user_id: UUID) -> str:
    return f"principal:{user_id}"


def _generation_key(user_id: UUID) -> str:
    return f"principal_gen:{user_id}"


def _field(trainer_id: UUID | None) -> str:
    return str(trainer_id) if trainer_id else "-"
