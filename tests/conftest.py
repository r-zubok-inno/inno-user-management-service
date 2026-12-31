from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime

from alembic.command import upgrade
from alembic.config import Config
from boto3 import client as boto_client
from fakeredis import FakeAsyncRedis
from pytest import MonkeyPatch, fixture
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession, create_async_engine
from testcontainers.community.postgres import PostgresContainer
from testcontainers.core.container import DockerContainer
from testcontainers.core.wait_strategies import LogMessageWaitStrategy

from src.core.config import Settings
from src.core.security import AccessTokenCodec, PasswordHasher
from src.db.session import SessionFactory
from src.integrations.s3_storage import S3ObjectStorage, S3StorageConfig
from src.services.factory import ServiceBuilder, ServiceDeps
from tests.fakes.camps import FakeCampSubmissionReader
from tests.fakes.clock import FrozenClock
from tests.fakes.purchases import FakePurchaseGateway
from tests.fakes.queue import InMemoryJobQueue
from tests.fakes.rsvp import FakeRsvpGateway
from tests.fakes.session import borrow
from tests.fakes.storage import InMemoryObjectStorage

APP_ROLE = "app_rw"
S3_BUCKET = "identity-test"
STRONG_PASSWORD = "correct-horse-battery-staple-91"
START = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)


@fixture
def settings() -> Settings:
    return Settings(
        _env_file=None,
        environment="test",
        database_url="postgresql+asyncpg://unused:unused@localhost/unused",
        redis_url="redis://localhost:6379/0",
        jwt_signing_key="k" * 32,
        hash_salt="s" * 16,
        delivery_encryption_key="d" * 32,
        argon2_time_cost=1,
        argon2_memory_cost_kib=8,
        argon2_parallelism=1,
    )


@fixture
def hasher(settings: Settings) -> PasswordHasher:
    return PasswordHasher(
        time_cost=settings.argon2_time_cost,
        memory_cost_kib=settings.argon2_memory_cost_kib,
        parallelism=settings.argon2_parallelism,
    )


@fixture
def clock() -> FrozenClock:
    return FrozenClock(START)


@fixture
def codec(settings: Settings, clock: FrozenClock) -> AccessTokenCodec:
    return AccessTokenCodec(
        signing_key=settings.jwt_signing_key.get_secret_value(),
        kid=settings.jwt_kid,
        ttl=settings.access_ttl,
        clock=clock,
    )


@fixture
async def redis() -> AsyncIterator[FakeAsyncRedis]:
    client = FakeAsyncRedis()
    yield client
    await client.aclose()


@fixture
def job_queue() -> InMemoryJobQueue:
    return InMemoryJobQueue()


@fixture
def object_storage(clock: FrozenClock) -> InMemoryObjectStorage:
    return InMemoryObjectStorage(clock)


@fixture
def rsvp() -> FakeRsvpGateway:
    return FakeRsvpGateway()


@fixture
def purchases() -> FakePurchaseGateway:
    return FakePurchaseGateway()


@fixture
def camp_reader() -> FakeCampSubmissionReader:
    return FakeCampSubmissionReader()


@fixture
def service_deps(
    settings: Settings,
    clock: FrozenClock,
    hasher: PasswordHasher,
    codec: AccessTokenCodec,
    redis: FakeAsyncRedis,
    object_storage: InMemoryObjectStorage,
    rsvp: FakeRsvpGateway,
    purchases: FakePurchaseGateway,
    camp_reader: FakeCampSubmissionReader,
) -> ServiceDeps:
    return ServiceDeps(
        clock=clock,
        settings=settings,
        hasher=hasher,
        codec=codec,
        redis=redis,
        storage=object_storage,
        rsvp=rsvp,
        purchases=purchases,
        camps=camp_reader,
    )


@fixture
def builder(
    db_session: AsyncSession, job_queue: InMemoryJobQueue, service_deps: ServiceDeps
) -> ServiceBuilder:
    return ServiceBuilder(session=db_session, queue=job_queue, deps=service_deps)


@fixture(scope="session")
def s3_endpoint() -> Iterator[str]:
    container = (
        DockerContainer("localstack/localstack:4.9")
        .with_env("SERVICES", "s3")
        .with_env("S3_SKIP_SIGNATURE_VALIDATION", "0")
        .with_exposed_ports(4566)
        .waiting_for(LogMessageWaitStrategy("Ready.").with_startup_timeout(60))
    )
    with container:
        endpoint = f"http://{container.get_container_host_ip()}:{container.get_exposed_port(4566)}"
        boto_client(
            "s3",
            endpoint_url=endpoint,
            region_name="us-east-1",
            aws_access_key_id="test",
            aws_secret_access_key="test",
        ).create_bucket(Bucket=S3_BUCKET)
        yield endpoint


@fixture
def s3_storage(s3_endpoint: str, clock: FrozenClock) -> S3ObjectStorage:
    return S3ObjectStorage(
        S3StorageConfig(
            bucket=S3_BUCKET,
            region="us-east-1",
            endpoint_url=s3_endpoint,
            public_endpoint_url=None,
            public_base_url=f"{s3_endpoint}/{S3_BUCKET}",
            access_key_id="test",
            secret_access_key="test",
        ),
        clock,
    )


@fixture(scope="session")
def postgres_url() -> Iterator[str]:
    # driver=None returns a plain `postgresql://` URL; asyncpg is selected below.
    with PostgresContainer("postgres:16", driver=None) as container:
        yield container.get_connection_url().replace("postgresql://", "postgresql+asyncpg://", 1)


@fixture(scope="session")
async def raw_engine(postgres_url: str) -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(postgres_url)
    yield engine
    await engine.dispose()


@fixture(scope="session")
async def migrated_engine(raw_engine: AsyncEngine) -> AsyncIterator[AsyncEngine]:
    async with raw_engine.begin() as connection:
        await connection.execute(text(f"CREATE ROLE {APP_ROLE} NOLOGIN"))
    with MonkeyPatch.context() as patch:
        patch.setenv("APP_DB_ROLE", APP_ROLE)
        async with raw_engine.begin() as connection:
            await connection.run_sync(_upgrade_to_head)
    yield raw_engine


@fixture
async def db_session(migrated_engine: AsyncEngine) -> AsyncIterator[AsyncSession]:
    """A session joined to an outer transaction that is rolled back after the test.

    Rule for tests: touch this session only inside `async with session.begin()` (services do),
    or through tests.helpers.read(), so autobegin never collides with a later begin().
    """
    async with migrated_engine.connect() as connection:
        outer = await connection.begin()
        session = AsyncSession(
            bind=connection, join_transaction_mode="create_savepoint", expire_on_commit=False
        )
        try:
            yield session
        finally:
            await session.close()
            await outer.rollback()


@fixture
def session_factory_for_jobs(db_session: AsyncSession) -> SessionFactory:
    return borrow(db_session)


@fixture
async def clean_committed_data(migrated_engine: AsyncEngine) -> AsyncIterator[None]:
    yield
    async with migrated_engine.begin() as connection:
        await _truncate(connection)


async def _truncate(connection: AsyncConnection) -> None:
    await connection.execute(
        text(
            "TRUNCATE content_items, rsvps, payment_methods, events, idempotency_keys, "
            "purchase_approvals, "
            "audit_log, user_erasures, "
            "impersonation_sessions, user_status_changes, "
            "availability_windows, share_link_events, trainer_player_links, "
            "share_links, player_profiles, coach_profiles, trainer_profiles, one_time_tokens, "
            "refresh_tokens, profiles, users CASCADE"
        )
    )


def _upgrade_to_head(sync_connection: object) -> None:
    config = Config("alembic.ini")
    config.attributes["connection"] = sync_connection
    upgrade(config, "head")
