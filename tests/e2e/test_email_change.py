from http import HTTPStatus

from httpx import AsyncClient
from pytest import mark
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.config import Settings
from src.core.errors import ErrorCode
from src.core.ports import JobName
from src.core.security import PasswordHasher
from tests.conftest import STRONG_PASSWORD
from tests.e2e.conftest import bearer, login
from tests.fakes.queue import InMemoryJobQueue
from tests.helpers import create_admin, create_user, read, reveal_token

pytestmark = mark.integration

_IP_LIMIT_PER_MINUTE = 300  # decision A3


async def test__email_change__confirm_records_the_replaced_address(
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    settings: Settings,
    job_queue: InMemoryJobQueue,
) -> None:
    await create_user(db_session, hasher, email="old@example.com")
    session = await login(client, "old@example.com")
    await client.post(
        "/api/v1/me/email-change",
        json={"new_email": "new@example.com", "current_password": STRONG_PASSWORD},
        headers=bearer(session["access_token"]),
    )
    token = await reveal_token(db_session, settings, job_queue, JobName.SEND_EMAIL_CHANGE)

    await client.post("/api/v1/auth/email-change/confirm", json={"token": token})

    rows = await read(db_session, lambda s: s.scalars(text("SELECT email FROM user_email_history")))
    assert list(rows) == ["old@example.com"]


async def test__email_change__new_address_logs_in_and_old_sessions_are_revoked(
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    job_queue: InMemoryJobQueue,
    settings: Settings,
) -> None:
    await create_user(db_session, hasher, email="old@example.com")
    session = await login(client, "old@example.com")

    requested = await client.post(
        "/api/v1/me/email-change",
        json={"new_email": "new@example.com", "current_password": STRONG_PASSWORD},
        headers=bearer(session["access_token"]),
    )
    token = await reveal_token(db_session, settings, job_queue, JobName.SEND_EMAIL_CHANGE)
    confirmed = await client.post("/api/v1/auth/email-change/confirm", json={"token": token})

    assert (requested.status_code, requested.json()) == (
        HTTPStatus.ACCEPTED,
        {"status": "accepted"},
    )
    assert confirmed.status_code == HTTPStatus.NO_CONTENT
    refreshed = await client.post(
        "/api/v1/auth/refresh", json={"refresh_token": session["refresh_token"]}
    )
    assert refreshed.status_code == HTTPStatus.UNAUTHORIZED
    old = await client.post(
        "/api/v1/auth/login",
        json={"identifier": "old@example.com", "password": STRONG_PASSWORD},
    )
    assert old.status_code == HTTPStatus.UNAUTHORIZED
    assert (await login(client, "new@example.com"))["access_token"]


async def test__email_change__request_while_impersonating_is_forbidden(
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    job_queue: InMemoryJobQueue,
) -> None:
    await create_admin(db_session, hasher)
    player = await create_user(db_session, hasher, email="old@example.com")
    admin = await login(client, "admin@example.com")
    started = await client.post(
        f"/api/v1/admin/users/{player.id}/impersonate",
        json={"reason": "support ticket 4711"},
        headers=bearer(admin["access_token"]),
    )

    response = await client.post(
        "/api/v1/me/email-change",
        json={"new_email": "new@example.com", "current_password": STRONG_PASSWORD},
        headers=bearer(started.json()["access_token"]),
    )

    assert response.status_code == HTTPStatus.FORBIDDEN
    assert response.json()["error_code"] == ErrorCode.IMPERSONATION_FORBIDDEN
    assert job_queue.sent == []


async def test__email_change__request_is_blocked_while_password_change_is_required(
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    job_queue: InMemoryJobQueue,
) -> None:
    await create_user(db_session, hasher, email="old@example.com", must_change_password=True)
    session = await login(client, "old@example.com")

    response = await client.post(
        "/api/v1/me/email-change",
        json={"new_email": "new@example.com", "current_password": STRONG_PASSWORD},
        headers=bearer(session["access_token"]),
    )

    assert response.status_code == HTTPStatus.FORBIDDEN
    assert response.json()["error_code"] == ErrorCode.PASSWORD_CHANGE_REQUIRED
    assert job_queue.sent == []


async def test__email_change__confirm_is_rate_limited_per_ip(client: AsyncClient) -> None:
    body = {"token": "x" * 43}
    for _ in range(_IP_LIMIT_PER_MINUTE):
        await client.post("/api/v1/auth/email-change/confirm", json=body)

    response = await client.post("/api/v1/auth/email-change/confirm", json=body)

    assert response.status_code == HTTPStatus.TOO_MANY_REQUESTS
    assert response.json()["error_code"] == ErrorCode.RATE_LIMITED
