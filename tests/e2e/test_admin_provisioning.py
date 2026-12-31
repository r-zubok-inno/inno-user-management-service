from http import HTTPStatus
from uuid import uuid4

from httpx import AsyncClient
from pytest import mark
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.config import Settings
from src.core.errors import ErrorCode
from src.core.ports import JobName
from src.core.security import PasswordHasher
from src.models.audit import AuditLog
from src.models.enums import UserStatus
from src.models.identity import OneTimeToken, User
from tests.conftest import STRONG_PASSWORD
from tests.e2e.conftest import bearer, login
from tests.fakes.queue import InMemoryJobQueue
from tests.helpers import create_admin, create_trainer, create_user, read, reveal_token

pytestmark = mark.integration

_PROVISION = "/api/v1/admin/users/trainers"
_BODY = {
    "email": "new.trainer@example.com",
    "first_name": "Nina",
    "last_name": "Coach",
    "business_name": "Nina Tennis",
    "slug": "nina-tennis",
    "timezone": "Europe/Minsk",
}


async def _admin(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> dict[str, str]:
    await create_admin(db_session, hasher)
    return bearer((await login(client, "admin@example.com"))["access_token"])


async def test__provision_trainer__creates_pending_trainer_token_job_and_audit(
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    job_queue: InMemoryJobQueue,
) -> None:
    headers = await _admin(client, db_session, hasher)

    response = await client.post(_PROVISION, json=_BODY, headers=headers)

    async def state(session: AsyncSession) -> tuple[User, int, list[str]]:
        user = (
            await session.execute(select(User).where(User.email == _BODY["email"]))
        ).scalar_one()
        tokens = len((await session.execute(select(OneTimeToken))).scalars().all())
        actions = list((await session.execute(select(AuditLog.action))).scalars())
        return user, tokens, actions

    user, tokens, actions = await read(db_session, state)
    body = response.json()
    assert response.status_code == HTTPStatus.CREATED
    assert body == {
        "id": str(user.id),
        "email": _BODY["email"],
        "business_name": "Nina Tennis",
        "slug": "nina-tennis",
        "status": "pending",
    }
    assert (user.status, user.must_change_password, tokens) == (UserStatus.PENDING, True, 1)
    assert "trainer.created" in actions
    assert [(job.job, job.job_id.startswith("send_trainer_invite:")) for job in job_queue.sent] == [
        (JobName.SEND_TRAINER_INVITE, True)
    ]


async def test__provision_trainer__invite_token_completes_setup_and_unlocks_login(
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    job_queue: InMemoryJobQueue,
    settings: Settings,
) -> None:
    headers = await _admin(client, db_session, hasher)
    await client.post(_PROVISION, json=_BODY, headers=headers)
    token = await reveal_token(db_session, settings, job_queue, JobName.SEND_TRAINER_INVITE)

    setup = await client.post(
        "/api/v1/auth/setup", json={"token": token, "new_password": STRONG_PASSWORD}
    )

    assert setup.status_code == HTTPStatus.OK
    assert setup.json()["user"]["status"] == "active"


async def test__provision_trainer__duplicate_email_and_slug_are_409_from_constraints(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    headers = await _admin(client, db_session, hasher)
    await create_trainer(db_session, hasher, email="taken@example.com", slug="taken")

    email = await client.post(
        _PROVISION, json={**_BODY, "email": "taken@example.com"}, headers=headers
    )
    slug = await client.post(_PROVISION, json={**_BODY, "slug": "taken"}, headers=headers)

    assert (email.json()["error_code"], slug.json()["error_code"]) == (
        ErrorCode.EMAIL_TAKEN,
        ErrorCode.SLUG_TAKEN,
    )


async def test__provision_trainer__validation_and_authorization(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    headers = await _admin(client, db_session, hasher)
    await create_trainer(db_session, hasher)
    trainer_headers = bearer((await login(client, "trainer@example.com"))["access_token"])

    bad_slug = await client.post(_PROVISION, json={**_BODY, "slug": "Bad Slug"}, headers=headers)
    bad_zone = await client.post(
        _PROVISION, json={**_BODY, "timezone": "Mars/Base"}, headers=headers
    )
    forbidden = await client.post(_PROVISION, json=_BODY, headers=trainer_headers)

    assert (bad_slug.status_code, bad_zone.status_code, forbidden.status_code) == (
        HTTPStatus.UNPROCESSABLE_ENTITY,
        HTTPStatus.UNPROCESSABLE_ENTITY,
        HTTPStatus.FORBIDDEN,
    )


async def test__resend_invite__supersedes_token_and_queues_a_new_job(
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    job_queue: InMemoryJobQueue,
) -> None:
    headers = await _admin(client, db_session, hasher)
    created = (await client.post(_PROVISION, json=_BODY, headers=headers)).json()

    response = await client.post(
        f"/api/v1/admin/users/{created['id']}/resend-invite", headers=headers
    )

    async def open_tokens(session: AsyncSession) -> int:
        rows = await session.execute(select(OneTimeToken).where(OneTimeToken.used_at.is_(None)))
        return len(rows.scalars().all())

    assert (response.status_code, response.json()) == (HTTPStatus.ACCEPTED, {"status": "accepted"})
    assert await read(db_session, open_tokens) == 1
    assert len(job_queue.sent) == 2


async def test__resend_invite__rejects_non_pending_or_non_trainer_and_rate_limits(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    headers = await _admin(client, db_session, hasher)
    active = await create_trainer(db_session, hasher)
    player = await create_user(db_session, hasher, email="p@example.com", status=UserStatus.PENDING)
    active_id, player_id = active.id, player.id  # later commits expire ORM instances
    pending = (await client.post(_PROVISION, json=_BODY, headers=headers)).json()

    active_response = await client.post(
        f"/api/v1/admin/users/{active_id}/resend-invite", headers=headers
    )
    player_response = await client.post(
        f"/api/v1/admin/users/{player_id}/resend-invite", headers=headers
    )
    codes = [
        (
            await client.post(f"/api/v1/admin/users/{pending['id']}/resend-invite", headers=headers)
        ).status_code
        for _ in range(4)
    ]

    assert active_response.json()["error_code"] == ErrorCode.INVALID_STATE_TRANSITION
    assert player_response.json()["error_code"] == ErrorCode.INVALID_STATE_TRANSITION
    assert codes == [HTTPStatus.ACCEPTED] * 3 + [HTTPStatus.TOO_MANY_REQUESTS]


async def test__resend_invite__unknown_user_is_404(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    headers = await _admin(client, db_session, hasher)

    response = await client.post(f"/api/v1/admin/users/{uuid4()}/resend-invite", headers=headers)

    assert (response.status_code, response.json()["error_code"]) == (
        HTTPStatus.NOT_FOUND,
        ErrorCode.NOT_FOUND,
    )


async def test__erase_pending_trainer__invite_token_is_purged_and_cannot_complete_setup(
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    job_queue: InMemoryJobQueue,
    settings: Settings,
) -> None:
    headers = await _admin(client, db_session, hasher)
    created = (await client.post(_PROVISION, json=_BODY, headers=headers)).json()
    token = await reveal_token(db_session, settings, job_queue, JobName.SEND_TRAINER_INVITE)

    erased = await client.delete(f"/api/v1/admin/users/{created['id']}", headers=headers)
    setup = await client.post(
        "/api/v1/auth/setup", json={"token": token, "new_password": STRONG_PASSWORD}
    )

    async def stored_token_data(
        session: AsyncSession,
    ) -> list[tuple[object, bytes | None, bool]]:
        rows = await session.execute(
            select(OneTimeToken.payload, OneTimeToken.delivery_ciphertext, OneTimeToken.used_at)
        )
        return [(payload, blob, used_at is not None) for payload, blob, used_at in rows]

    assert erased.status_code == HTTPStatus.OK
    assert await read(db_session, stored_token_data) == [(None, None, True)]
    assert (setup.status_code, setup.json()["error_code"]) == (
        HTTPStatus.BAD_REQUEST,
        ErrorCode.TOKEN_INVALID,
    )


async def test__provision_trainer__accepts_the_spec_request_and_optional_business_fields(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    await create_admin(db_session, hasher)
    headers = bearer((await login(client, "admin@example.com"))["access_token"])
    body = {
        "email": "bob@hoops.io",
        "first_name": "Bob",
        "last_name": "Ray",
        "phone": "+15551234567",
        "business_name": "Hoops Academy",
        "slug": "hoops-academy",
        "address": "1 Court St",
        "website": "https://hoops.io",
        "description": "Basketball school",
    }

    created = await client.post("/api/v1/admin/users/trainers", json=body, headers=headers)
    detail = await client.get(f"/api/v1/admin/users/{created.json()['id']}", headers=headers)

    assert created.status_code == HTTPStatus.CREATED, created.text
    assert (detail.json()["phone"], detail.json()["timezone"]) == ("+15551234567", "UTC")
    assert detail.json()["trainer_profile"] == {
        "business_name": "Hoops Academy",
        "slug": "hoops-academy",
        "address": "1 Court St",
        "website": "https://hoops.io/",
        "description": "Basketball school",
    }
