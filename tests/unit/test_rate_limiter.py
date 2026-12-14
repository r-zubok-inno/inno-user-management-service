from datetime import timedelta

from fakeredis import FakeAsyncRedis
from pytest import fixture, raises

from src.core.errors import DomainError, ErrorCode
from src.core.rate_limit import LOGIN_PER_IDENTIFIER, RateLimiter, RateRule
from tests.fakes.clock import FrozenClock

_RULE = RateRule(name="test", limit=3, window_seconds=60)


@fixture
async def redis() -> FakeAsyncRedis:
    return FakeAsyncRedis()


async def test__rate_limiter__allows_up_to_limit_then_raises_with_retry_after(
    redis: FakeAsyncRedis, clock: FrozenClock
) -> None:
    limiter = RateLimiter(redis, clock)
    for _ in range(3):
        await limiter.hit(_RULE, "subject")

    with raises(DomainError) as error:
        await limiter.hit(_RULE, "subject")

    assert error.value.code is ErrorCode.RATE_LIMITED
    assert 1 <= int(error.value.headers["Retry-After"]) <= 60


async def test__rate_limiter__window_rolls_over(redis: FakeAsyncRedis, clock: FrozenClock) -> None:
    limiter = RateLimiter(redis, clock)
    for _ in range(3):
        await limiter.hit(_RULE, "subject")

    clock.advance(timedelta(seconds=60))

    await limiter.hit(_RULE, "subject")


async def test__rate_limiter__subjects_are_independent_and_not_stored_in_clear(
    redis: FakeAsyncRedis, clock: FrozenClock
) -> None:
    limiter = RateLimiter(redis, clock)
    for _ in range(3):
        await limiter.hit(_RULE, "player@example.com")

    await limiter.hit(_RULE, "other@example.com")

    assert all(b"example.com" not in key for key in await redis.keys("*"))


def test__rate_rules__match_the_contract() -> None:
    assert (LOGIN_PER_IDENTIFIER.limit, LOGIN_PER_IDENTIFIER.window_seconds) == (5, 60)


async def test__rate_limiter__check_does_not_count_and_refuses_once_exhausted(
    redis: FakeAsyncRedis, clock: FrozenClock
) -> None:
    limiter = RateLimiter(redis, clock)
    for _ in range(10):
        await limiter.check(_RULE, "subject")  # never counts
    for _ in range(3):
        await limiter.hit(_RULE, "subject")

    with raises(DomainError) as error:
        await limiter.check(_RULE, "subject")

    assert error.value.code is ErrorCode.RATE_LIMITED
