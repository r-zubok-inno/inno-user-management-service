"""Share-link sign-up under real parallelism: HTTP in, committed transactions underneath."""

from asyncio import create_task, gather, sleep, wait_for
from collections import Counter
from collections.abc import AsyncIterator
from datetime import timedelta
from http import HTTPStatus

from fakeredis import FakeAsyncRedis
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response
from pytest import fixture, mark
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine

from src.api.state import AppState
from src.core.config import Settings
from src.core.errors import ErrorCode
from src.core.security import AccessTokenCodec, PasswordHasher
from src.db.session import create_session_factory
from src.main import create_app
from src.models.enums import ShareLinkKind
from src.models.profiles import ShareLink, TrainerPlayerLink
from tests.conftest import START, STRONG_PASSWORD
from tests.fakes.camps import FakeCampSubmissionReader
from tests.fakes.clock import FrozenClock
from tests.fakes.purchases import FakePurchaseGateway
from tests.fakes.queue import InMemoryJobQueue
from tests.fakes.rsvp import FakeRsvpGateway
from tests.fakes.storage import InMemoryObjectStorage
from tests.helpers import create_share_link, create_trainer

pytestmark = mark.integration

_COACH_PARALLEL = 20
_STATIC_PARALLEL = 200
_POOL_SIZE = 20  # equals _COACH_PARALLEL; stays well below Postgres max_connections
_POOL_TIMEOUT_SECONDS = 60
_WAIT_TIMEOUT_SECONDS = 30
_POLL_SECONDS = 0.05
_INVITEE = "invitee@example.com"
_LOCK_WAITERS = text(
    "SELECT count(*) FROM pg_stat_activity "
    "WHERE datname = current_database() AND wait_event_type = 'Lock'"
)


@fixture
async def pooled_engine(
    postgres_url: str, migrated_engine: AsyncEngine, clean_committed_data: None
) -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(
        postgres_url,
        pool_size=_POOL_SIZE,
        max_overflow=0,
        pool_timeout=_POOL_TIMEOUT_SECONDS,
    )
    yield engine
    await engine.dispose()


@fixture
def app(
    pooled_engine: AsyncEngine,
    settings: Settings,
    clock: FrozenClock,
    hasher: PasswordHasher,
    codec: AccessTokenCodec,
    redis: FakeAsyncRedis,
    object_storage: InMemoryObjectStorage,
    rsvp: FakeRsvpGateway,
    purchases: FakePurchaseGateway,
    camp_reader: FakeCampSubmissionReader,
) -> FastAPI:
    return create_app(
        AppState(
            settings=settings,
            session_factory=create_session_factory(pooled_engine),
            redis=redis,
            clock=clock,
            hasher=hasher,
            codec=codec,
            job_queue_factory=InMemoryJobQueue,
            object_storage=object_storage,
            rsvp=rsvp,
            purchases=purchases,
            camps=camp_reader,
        )
    )


async def test__register_concurrency__twenty_redemptions_of_a_coach_link_have_one_winner(
    app: FastAPI, migrated_engine: AsyncEngine, hasher: PasswordHasher
) -> None:
    link = await _committed_link(migrated_engine, hasher, ShareLinkKind.COACH_UNIQUE)

    async with AsyncSession(migrated_engine) as holder:
        async with holder.begin():
            # Holding the link row lines all requests up inside the database, then frees them.
            await holder.execute(
                select(ShareLink.id).where(ShareLink.id == link.id).with_for_update()
            )
            requests = [
                create_task(_register(app, number, link.code, _INVITEE))
                for number in range(_COACH_PARALLEL)
            ]
            await wait_for(
                _until_lock_waiters(migrated_engine, _COACH_PARALLEL), _WAIT_TIMEOUT_SECONDS
            )
        responses = await wait_for(gather(*requests), _WAIT_TIMEOUT_SECONDS)

    assert Counter(response.status_code for response in responses) == {
        HTTPStatus.CREATED: 1,
        HTTPStatus.NOT_FOUND: _COACH_PARALLEL - 1,
    }
    assert {
        response.json()["error_code"]
        for response in responses
        if response.status_code == HTTPStatus.NOT_FOUND
    } == {ErrorCode.SHARE_LINK_INVALID}


async def test__register_concurrency__200_signups_on_a_static_link_lose_no_writes(
    app: FastAPI, migrated_engine: AsyncEngine, hasher: PasswordHasher
) -> None:
    link = await _committed_link(migrated_engine, hasher, ShareLinkKind.PLAYER_STATIC)

    responses = await gather(
        *(
            _register(app, number, link.code, f"player{number}@example.com")
            for number in range(_STATIC_PARALLEL)
        )
    )

    assert Counter(response.status_code for response in responses) == {
        HTTPStatus.CREATED: _STATIC_PARALLEL
    }
    async with AsyncSession(migrated_engine) as session:
        links = await session.scalar(select(func.count()).select_from(TrainerPlayerLink))
        uses = await session.scalar(select(ShareLink.use_count).where(ShareLink.id == link.id))
    assert (links, uses) == (_STATIC_PARALLEL, _STATIC_PARALLEL)


async def _committed_link(
    engine: AsyncEngine, hasher: PasswordHasher, kind: ShareLinkKind
) -> ShareLink:
    coach = kind is ShareLinkKind.COACH_UNIQUE
    async with AsyncSession(engine, expire_on_commit=False) as session:
        trainer = await create_trainer(session, hasher)
        return await create_share_link(
            session,
            trainer,
            kind=kind,
            target_email=_INVITEE if coach else None,
            expires_at=START + timedelta(days=7) if coach else None,
        )


async def _register(app: FastAPI, number: int, code: str, email: str) -> Response:
    # A distinct client address per request keeps the per-IP sign-up limit out of the test.
    transport = ASGITransport(app=app, client=(f"10.0.{number // 250}.{number % 250 + 1}", 50000))
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.post(
            "/api/v1/auth/register",
            params={"share_code": code},
            json={
                "email": email,
                "password": STRONG_PASSWORD,
                "first_name": "Nina",
                "last_name": "Player",
                "timezone": "UTC",
            },
        )


async def _until_lock_waiters(engine: AsyncEngine, expected: int) -> None:
    while True:
        # A new connection block per poll: the statistics view is a per-transaction snapshot.
        async with engine.connect() as connection:
            if await connection.scalar(_LOCK_WAITERS) >= expected:
                return
        await sleep(_POLL_SECONDS)
