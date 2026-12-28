from collections.abc import AsyncIterator
from http import HTTPStatus

from fakeredis import FakeAsyncRedis
from httpx import ASGITransport, AsyncClient
from pytest import fixture
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.state import AppState
from src.core.config import Settings
from src.core.ports import JobQueue
from src.core.security import AccessTokenCodec, PasswordHasher
from src.main import create_app
from tests.conftest import STRONG_PASSWORD
from tests.fakes.camps import FakeCampSubmissionReader
from tests.fakes.clock import FrozenClock
from tests.fakes.purchases import FakePurchaseGateway
from tests.fakes.queue import InMemoryJobQueue
from tests.fakes.rsvp import FakeRsvpGateway
from tests.fakes.session import borrow
from tests.fakes.storage import InMemoryObjectStorage


@fixture
def app_state(
    settings: Settings,
    clock: FrozenClock,
    hasher: PasswordHasher,
    codec: AccessTokenCodec,
    redis: FakeAsyncRedis,
    job_queue: InMemoryJobQueue,
    object_storage: InMemoryObjectStorage,
    rsvp: FakeRsvpGateway,
    purchases: FakePurchaseGateway,
    camp_reader: FakeCampSubmissionReader,
    db_session: AsyncSession,
) -> AppState:
    def _queue() -> JobQueue:
        return job_queue

    return AppState(
        settings=settings,
        session_factory=borrow(db_session),
        redis=redis,
        clock=clock,
        hasher=hasher,
        codec=codec,
        job_queue_factory=_queue,
        object_storage=object_storage,
        rsvp=rsvp,
        purchases=purchases,
        camps=camp_reader,
    )


@fixture
async def client(app_state: AppState) -> AsyncIterator[AsyncClient]:
    app = create_app(app_state)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        yield http


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def login(
    client: AsyncClient, identifier: str, password: str = STRONG_PASSWORD
) -> dict[str, str]:
    """POST /auth/login and return the AuthResponse JSON (access_token, refresh_token, ...)."""
    response = await client.post(
        "/api/v1/auth/login", json={"identifier": identifier, "password": password}
    )
    assert response.status_code == HTTPStatus.OK, response.text
    tokens: dict[str, str] = response.json()
    return tokens
