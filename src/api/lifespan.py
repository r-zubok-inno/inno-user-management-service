from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from arq import create_pool
from arq.connections import RedisSettings
from fastapi import FastAPI
from redis.asyncio import Redis

from src.api.state import AppState
from src.core.clock import SystemClock
from src.core.config import get_settings
from src.core.logging import configure_logging
from src.core.security import AccessTokenCodec, PasswordHasher
from src.db.session import create_engine, create_session_factory
from src.integrations.arq_queue import ArqJobQueue
from src.integrations.local_commerce import LocalPurchaseGateway, LocalRsvpGateway
from src.integrations.s3_storage import build_object_storage
from src.integrations.stub_gateways import (
    NoCommitmentsRsvpGateway,
    UnavailableCampSubmissionReader,
    UnavailablePurchaseGateway,
)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    configure_logging()
    clock = SystemClock()
    engine = create_engine(settings.database_url)
    arq_pool = await create_pool(RedisSettings.from_dsn(settings.redis_url))
    session_factory = create_session_factory(engine)
    # The local adapters move no money, so production keeps the refusing stubs.
    local_commerce = settings.environment != "production"
    app.state.app_state = AppState(
        settings=settings,
        session_factory=session_factory,
        redis=Redis.from_url(settings.redis_url),
        clock=clock,
        hasher=PasswordHasher(
            time_cost=settings.argon2_time_cost,
            memory_cost_kib=settings.argon2_memory_cost_kib,
            parallelism=settings.argon2_parallelism,
            max_concurrency=settings.hashing_concurrency,
        ),
        codec=AccessTokenCodec(
            signing_key=settings.jwt_signing_key.get_secret_value(),
            kid=settings.jwt_kid,
            ttl=settings.access_ttl,
            clock=clock,
        ),
        job_queue_factory=lambda: ArqJobQueue(arq_pool),
        object_storage=build_object_storage(settings, clock),
        rsvp=(
            LocalRsvpGateway(session_factory, clock)
            if local_commerce
            else NoCommitmentsRsvpGateway()
        ),
        purchases=(
            LocalPurchaseGateway(session_factory, clock)
            if local_commerce
            else UnavailablePurchaseGateway()
        ),
        camps=UnavailableCampSubmissionReader(),
        engine=engine,
    )
    try:
        yield
    finally:
        await app.state.app_state.redis.aclose()
        await arq_pool.aclose()
        await engine.dispose()
