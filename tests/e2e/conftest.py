from collections.abc import AsyncIterator, Awaitable, Callable
from http import HTTPStatus
from re import escape, fullmatch, sub
from typing import Any

from fakeredis import FakeAsyncRedis
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Request, Response
from pytest import fixture
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.state import AppState
from src.core.config import Settings
from src.core.errors import ErrorCode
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
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        event_hooks={"response": [_documented_errors_check(app)]},
    ) as http:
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


def _documented_errors_check(app: FastAPI) -> Callable[[Response], Awaitable[None]]:
    """Fails a test that receives an error its operation does not list in OpenAPI.

    Codes raised by services cannot be derived from the route, so this is what checks them.
    """

    async def _check(response: Response) -> None:
        if response.status_code < HTTPStatus.BAD_REQUEST:
            return
        operation = _operation(app.openapi()["paths"], response.request)
        if operation is None:
            return
        await response.aread()
        code = response.json()["error_code"]
        if code == ErrorCode.INTERNAL_ERROR:  # can occur anywhere, so it is not listed
            return
        documented = operation["responses"].get(str(response.status_code), {})
        assert code in documented.get("description", "").split(", "), (
            f"{response.request.method} {response.request.url.path}: "
            f"{response.status_code} {code} is not in OpenAPI"
        )

    return _check


def _operation(paths: dict[str, Any], request: Request) -> dict[str, Any] | None:
    # Literal paths first, so `/users/trainers` is not read as `/users/{user_id}`.
    for template in sorted(paths, key=lambda path: path.count("{")):
        pattern = sub(r"\\\{[^}]*?\\\}", "[^/]+", escape(template))
        operation = paths[template].get(request.method.lower())
        if operation is not None and fullmatch(pattern, request.url.path):
            found: dict[str, Any] = operation
            return found
    return None
