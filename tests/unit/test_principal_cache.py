from uuid import uuid4

from fakeredis import FakeAsyncRedis
from pytest_mock import MockerFixture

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


async def test__principal_cache__invalidate_many_drops_every_user_and_bumps_generation(
    redis: FakeAsyncRedis,
) -> None:
    cache = PrincipalCache(redis, ttl_seconds=30)
    first, second = uuid4(), uuid4()
    state = PrincipalState(Role.PLAYER, UserStatus.ACTIVE, False, True, True)
    generations_before = {}
    for user_id in (first, second):
        generations_before[user_id] = await cache.generation(user_id)
        await cache.set(user_id, None, state, generation=generations_before[user_id])

    await cache.invalidate_many([first, second, first])  # duplicate id is processed once

    assert [await cache.get(first, None), await cache.get(second, None)] == [None, None]
    assert [await cache.generation(user_id) for user_id in (first, second)] == [
        generations_before[first] + 1,
        generations_before[second] + 1,
    ]


async def test__principal_cache__invalidate_many_uses_one_pipeline_per_chunk(
    mocker: MockerFixture,
) -> None:
    redis = mocker.MagicMock()
    pipelines: list[object] = []

    def make_pipeline(*, transaction: bool) -> object:
        pipeline = mocker.MagicMock()
        pipeline.__aenter__ = mocker.AsyncMock(return_value=pipeline)
        pipeline.__aexit__ = mocker.AsyncMock(return_value=False)
        pipeline.execute = mocker.AsyncMock()
        pipelines.append(pipeline)
        return pipeline

    redis.pipeline.side_effect = make_pipeline
    cache = PrincipalCache(redis, ttl_seconds=30)

    await cache.invalidate_many([uuid4() for _ in range(1001)])

    assert len(pipelines) == 3  # 500 + 500 + 1
