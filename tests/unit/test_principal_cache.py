from uuid import uuid4

from fakeredis import FakeAsyncRedis

from src.models.enums import Role, UserStatus
from src.services.principal_cache import PrincipalCache, PrincipalState

_STATE = PrincipalState(Role.PLAYER, UserStatus.ACTIVE, False, True, True)


async def test__principal_cache__round_trips_and_expires() -> None:
    redis = FakeAsyncRedis()
    cache = PrincipalCache(redis, ttl_seconds=30)
    user_id, trainer_id = uuid4(), uuid4()

    assert await cache.get(user_id, trainer_id) is None
    assert await cache.set(user_id, trainer_id, _STATE, generation=0)

    assert await cache.get(user_id, trainer_id) == _STATE
    assert 0 < await redis.ttl(f"principal:{user_id}") <= 30


async def test__principal_cache__invalidate_drops_every_tenant_context() -> None:
    cache = PrincipalCache(FakeAsyncRedis(), ttl_seconds=30)
    user_id = uuid4()
    await cache.set(user_id, None, _STATE, generation=0)
    await cache.set(user_id, uuid4(), _STATE, generation=0)

    await cache.invalidate(user_id)

    assert await cache.get(user_id, None) is None


async def test__principal_cache__set_is_refused_after_invalidation_since_generation_was_read() -> (
    None
):
    cache = PrincipalCache(FakeAsyncRedis(), ttl_seconds=30)
    user_id = uuid4()
    generation = await cache.generation(user_id)

    await cache.invalidate(user_id)  # a writer committed between the DB read and the cache write
    stored = await cache.set(user_id, None, _STATE, generation=generation)

    assert stored is False
    assert await cache.get(user_id, None) is None
    assert await cache.generation(user_id) == generation + 1
