from asyncio import gather
from datetime import timedelta

from fakeredis import FakeAsyncRedis
from pytest import fixture, mark, raises
from pytest_mock import MockerFixture
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from src.core.config import Settings
from src.core.context import RequestContext
from src.core.errors import DomainError, ErrorCode
from src.core.security import AccessTokenCodec, PasswordHasher
from src.models.enums import Role, UserStatus
from src.services.auth import AuthService
from src.services.factory import ServiceBuilder, ServiceDeps
from tests.conftest import STRONG_PASSWORD
from tests.fakes.camps import FakeCampSubmissionReader
from tests.fakes.clock import FrozenClock
from tests.fakes.purchases import FakePurchaseGateway
from tests.fakes.queue import InMemoryJobQueue
from tests.fakes.rsvp import FakeRsvpGateway
from tests.fakes.storage import InMemoryObjectStorage
from tests.helpers import create_user

pytestmark = mark.integration

_CTX = RequestContext(ip="203.0.113.7", ip_hash="iph", ua_hash="uah", request_id="req-12345678")
_REQUEST = {"method": "POST", "path": "/api/v1/auth/refresh"}


@fixture
def hasher(settings: Settings) -> PasswordHasher:
    return PasswordHasher(time_cost=1, memory_cost_kib=8, parallelism=1)


@fixture
def codec(settings: Settings, clock: FrozenClock) -> AccessTokenCodec:
    return AccessTokenCodec(signing_key="k" * 32, kid="k1", ttl=settings.access_ttl, clock=clock)


def _service(
    session: AsyncSession,
    settings: Settings,
    clock: FrozenClock,
    hasher: PasswordHasher,
    codec: AccessTokenCodec,
    redis: FakeAsyncRedis,
    queue: InMemoryJobQueue,
) -> AuthService:
    deps = ServiceDeps(
        clock=clock,
        settings=settings,
        hasher=hasher,
        codec=codec,
        redis=redis,
        storage=InMemoryObjectStorage(clock),
        rsvp=FakeRsvpGateway(),
        purchases=FakePurchaseGateway(),
        camps=FakeCampSubmissionReader(),
    )
    return ServiceBuilder(session=session, queue=queue, deps=deps).auth()


async def test__auth_service__login_returns_tokens_and_stamps_last_login(
    db_session: AsyncSession,
    settings: Settings,
    clock: FrozenClock,
    hasher: PasswordHasher,
    codec: AccessTokenCodec,
) -> None:
    trainer = await create_user(db_session, hasher, role=Role.TRAINER)
    service = _service(
        db_session, settings, clock, hasher, codec, FakeAsyncRedis(), InMemoryJobQueue()
    )

    result = await service.login(trainer.email, STRONG_PASSWORD, _CTX)

    assert result.user.id == trainer.id
    assert result.tokens.trainer_id == trainer.id  # trainer's default context is its own id
    assert codec.decode(result.tokens.access_token).user_id == trainer.id
    assert result.user.last_login_at == clock.now()


async def test__auth_service__login_failures_share_one_error_and_always_hash(
    db_session: AsyncSession,
    settings: Settings,
    clock: FrozenClock,
    hasher: PasswordHasher,
    codec: AccessTokenCodec,
    mocker: MockerFixture,
) -> None:
    await create_user(db_session, hasher, email="active@example.com")
    await create_user(db_session, hasher, email="gone@example.com", status=UserStatus.INACTIVE)
    service = _service(
        db_session, settings, clock, hasher, codec, FakeAsyncRedis(), InMemoryJobQueue()
    )
    dummy = mocker.spy(hasher, "dummy_verify")

    errors: list[DomainError] = []
    for identifier, password in (
        ("nobody@example.com", STRONG_PASSWORD),
        ("active@example.com", "wrong-password-123"),
        ("gone@example.com", STRONG_PASSWORD),
    ):
        with raises(DomainError) as error:
            await service.login(identifier, password, _CTX)
        errors.append(error.value)

    assert {(e.code, e.message) for e in errors} == {
        (ErrorCode.INVALID_CREDENTIALS, "Invalid credentials.")
    }
    assert dummy.call_count == 1  # unknown account only; the other two verified the real hash


async def test__auth_service__refresh_rotation_and_reuse_revokes_family_durably(
    db_session: AsyncSession,
    settings: Settings,
    clock: FrozenClock,
    hasher: PasswordHasher,
    codec: AccessTokenCodec,
) -> None:
    user = await create_user(db_session, hasher)
    service = _service(
        db_session, settings, clock, hasher, codec, FakeAsyncRedis(), InMemoryJobQueue()
    )
    first = (await service.login(user.email, STRONG_PASSWORD, _CTX)).tokens
    second = await service.refresh(first.refresh_token, _CTX, request_metadata=_REQUEST)
    clock.advance(timedelta(seconds=settings.refresh_grace_seconds + 1))

    with raises(DomainError) as reuse:
        await service.refresh(first.refresh_token, _CTX, request_metadata=_REQUEST)
    with raises(DomainError) as after:
        await service.refresh(second.refresh_token, _CTX, request_metadata=_REQUEST)

    assert reuse.value.code is ErrorCode.REFRESH_REUSE_DETECTED
    assert after.value.code is ErrorCode.REFRESH_INVALID  # revocation survived the raised error


async def test__auth_service__logout_revokes_only_callers_family(
    db_session: AsyncSession,
    settings: Settings,
    clock: FrozenClock,
    hasher: PasswordHasher,
    codec: AccessTokenCodec,
) -> None:
    user = await create_user(db_session, hasher)
    other = await create_user(db_session, hasher, email="other@example.com")
    service = _service(
        db_session, settings, clock, hasher, codec, FakeAsyncRedis(), InMemoryJobQueue()
    )
    mine = (await service.login(user.email, STRONG_PASSWORD, _CTX)).tokens
    theirs = (await service.login(other.email, STRONG_PASSWORD, _CTX)).tokens

    await service.logout(other.id, mine.refresh_token, _CTX)  # not the caller's token: no effect
    await service.logout(user.id, mine.refresh_token, _CTX)

    await service.refresh(theirs.refresh_token, _CTX, request_metadata=_REQUEST)
    with raises(DomainError) as error:
        await service.refresh(mine.refresh_token, _CTX, request_metadata=_REQUEST)
    assert error.value.code is ErrorCode.REFRESH_INVALID


async def test__auth_service__concurrent_refresh_of_one_token_never_trips_reuse_detection(
    migrated_engine: AsyncEngine,
    settings: Settings,
    clock: FrozenClock,
    hasher: PasswordHasher,
    codec: AccessTokenCodec,
    clean_committed_data: None,
) -> None:
    factory = async_sessionmaker(migrated_engine, expire_on_commit=False)
    redis = FakeAsyncRedis()
    async with factory() as seed_session:
        user = await create_user(seed_session, hasher, email="race@example.com")
        seeded = _service(seed_session, settings, clock, hasher, codec, redis, InMemoryJobQueue())
        presented = (await seeded.login(user.email, STRONG_PASSWORD, _CTX)).tokens.refresh_token

    async def attempt() -> str:
        async with factory() as session:
            service = _service(session, settings, clock, hasher, codec, redis, InMemoryJobQueue())
            return (await service.refresh(presented, _CTX, request_metadata=_REQUEST)).refresh_token

    results = await gather(attempt(), attempt())

    assert results[0] == results[1]  # one rotation, one grace replay, no REFRESH_REUSE_DETECTED
