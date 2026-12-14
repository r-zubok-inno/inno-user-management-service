from datetime import timedelta
from http import HTTPStatus
from uuid import uuid7

from httpx import AsyncClient
from pytest import mark
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.config import Settings
from src.core.ports import JobName
from src.core.security import PasswordHasher, hash_token
from src.models.audit import AuditLog
from src.models.enums import OneTimeTokenPurpose, Role, UserStatus
from src.models.identity import OneTimeToken
from tests.conftest import STRONG_PASSWORD
from tests.e2e.conftest import bearer
from tests.fakes.clock import FrozenClock
from tests.fakes.queue import InMemoryJobQueue
from tests.helpers import (
    create_user,
    delivery_ciphertext_of,
    read,
    reveal_token,
    sent_ott_id,
)

pytestmark = mark.integration

_NEW_PASSWORD = "another-strong-passphrase-77"
_RESET = "/api/v1/auth/password-reset"


async def test__password_reset__request_is_always_202_and_enqueues_only_for_known_active_users(
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    job_queue: InMemoryJobQueue,
    settings: Settings,
) -> None:
    await create_user(db_session, hasher, email="known@example.com")

    known = await client.post(f"{_RESET}/request", json={"email": "known@example.com"})
    unknown = await client.post(f"{_RESET}/request", json={"email": "ghost@example.com"})

    assert (known.status_code, known.json()) == (HTTPStatus.ACCEPTED, {"status": "accepted"})
    assert (unknown.status_code, unknown.json()) == (known.status_code, known.json())
    assert [item.job for item in job_queue.sent] == [JobName.SEND_PASSWORD_RESET]


async def test__password_reset__confirm_changes_password_revokes_sessions_and_is_single_use(
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    job_queue: InMemoryJobQueue,
    settings: Settings,
) -> None:
    await create_user(db_session, hasher, email="known@example.com")
    login = (
        await client.post(
            "/api/v1/auth/login",
            json={"identifier": "known@example.com", "password": STRONG_PASSWORD},
        )
    ).json()
    await client.post(f"{_RESET}/request", json={"email": "known@example.com"})
    token = await reveal_token(db_session, settings, job_queue, JobName.SEND_PASSWORD_RESET)

    confirm = await client.post(
        f"{_RESET}/confirm", json={"token": token, "new_password": _NEW_PASSWORD}
    )
    again = await client.post(
        f"{_RESET}/confirm", json={"token": token, "new_password": _NEW_PASSWORD}
    )
    old_refresh = await client.post(
        "/api/v1/auth/refresh", json={"refresh_token": login["refresh_token"]}
    )
    new_login = await client.post(
        "/api/v1/auth/login", json={"identifier": "known@example.com", "password": _NEW_PASSWORD}
    )

    assert confirm.status_code == HTTPStatus.NO_CONTENT
    assert (again.status_code, again.json()["error_code"]) == (
        HTTPStatus.BAD_REQUEST,
        "TOKEN_INVALID",
    )
    assert old_refresh.json()["error_code"] == "REFRESH_INVALID"
    assert new_login.status_code == HTTPStatus.OK


async def test__password_reset__newer_request_supersedes_older_token(
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    job_queue: InMemoryJobQueue,
    settings: Settings,
) -> None:
    await create_user(db_session, hasher, email="known@example.com")
    await client.post(f"{_RESET}/request", json={"email": "known@example.com"})
    first = await reveal_token(db_session, settings, job_queue, JobName.SEND_PASSWORD_RESET)
    await client.post(f"{_RESET}/request", json={"email": "known@example.com"})

    response = await client.post(
        f"{_RESET}/confirm", json={"token": first, "new_password": _NEW_PASSWORD}
    )

    assert response.json()["error_code"] == "TOKEN_INVALID"


async def test__password_reset__expired_token_and_weak_password(
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    job_queue: InMemoryJobQueue,
    settings: Settings,
    clock: FrozenClock,
) -> None:
    await create_user(db_session, hasher, email="known@example.com")
    await client.post(f"{_RESET}/request", json={"email": "known@example.com"})
    token = await reveal_token(db_session, settings, job_queue, JobName.SEND_PASSWORD_RESET)

    weak = await client.post(
        f"{_RESET}/confirm", json={"token": token, "new_password": "password1234"}
    )
    clock.advance(timedelta(hours=1))
    expired = await client.post(
        f"{_RESET}/confirm", json={"token": token, "new_password": _NEW_PASSWORD}
    )

    assert (weak.status_code, weak.json()["error_code"]) == (
        HTTPStatus.UNPROCESSABLE_ENTITY,
        "WEAK_PASSWORD",
    )
    assert "password1234" not in weak.text
    assert (
        expired.json()["error_code"] == "TOKEN_INVALID"
    )  # the weak attempt did not burn the token; time did


async def test__password_reset__request_is_limited_to_five_per_hour_per_email(
    client: AsyncClient,
) -> None:
    statuses = [
        (await client.post(f"{_RESET}/request", json={"email": "ghost@example.com"})).status_code
        for _ in range(6)
    ]

    assert statuses == [HTTPStatus.ACCEPTED] * 5 + [HTTPStatus.TOO_MANY_REQUESTS]


async def test__verify_email__flow_resend_and_confirm(
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    job_queue: InMemoryJobQueue,
    settings: Settings,
) -> None:
    await create_user(db_session, hasher, email="player@example.com")
    login = (
        await client.post(
            "/api/v1/auth/login",
            json={"identifier": "player@example.com", "password": STRONG_PASSWORD},
        )
    ).json()

    resend = await client.post(
        "/api/v1/auth/verify-email/resend", headers=bearer(login["access_token"])
    )
    token = await reveal_token(db_session, settings, job_queue, JobName.SEND_VERIFICATION_EMAIL)
    verify = await client.post("/api/v1/auth/verify-email", json={"token": token})
    reuse = await client.post("/api/v1/auth/verify-email", json={"token": token})
    resend_verified = await client.post(
        "/api/v1/auth/verify-email/resend", headers=bearer(login["access_token"])
    )
    me_state = await client.post(
        "/api/v1/auth/login", json={"identifier": "player@example.com", "password": STRONG_PASSWORD}
    )

    assert (resend.status_code, resend.json()) == (HTTPStatus.ACCEPTED, {"status": "accepted"})
    assert verify.status_code == HTTPStatus.NO_CONTENT
    assert reuse.json()["error_code"] == "TOKEN_INVALID"
    assert resend_verified.status_code == HTTPStatus.ACCEPTED
    assert len(job_queue.sent) == 1  # already verified: nothing sent
    assert me_state.json()["user"]["email_verified"] is True


async def test__verify_resend__is_limited_to_three_per_hour_per_user(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    await create_user(db_session, hasher, email="player@example.com")
    login = (
        await client.post(
            "/api/v1/auth/login",
            json={"identifier": "player@example.com", "password": STRONG_PASSWORD},
        )
    ).json()

    statuses = [
        (
            await client.post(
                "/api/v1/auth/verify-email/resend", headers=bearer(login["access_token"])
            )
        ).status_code
        for _ in range(4)
    ]

    assert statuses == [HTTPStatus.ACCEPTED] * 3 + [HTTPStatus.TOO_MANY_REQUESTS]


async def test__setup__activates_pending_trainer_and_returns_tokens(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, clock: FrozenClock
) -> None:
    trainer = await create_user(
        db_session,
        hasher,
        email="coach-t@example.com",
        role=Role.TRAINER,
        status=UserStatus.PENDING,
        must_change_password=True,
    )
    raw = "setup-token-" + "x" * 32
    async with db_session.begin():
        db_session.add(
            OneTimeToken(
                id=uuid7(),
                user_id=trainer.id,
                purpose=OneTimeTokenPurpose.TRAINER_SETUP,
                token_hash=hash_token(raw),
                expires_at=clock.now() + timedelta(hours=24),
            )
        )

    response = await client.post(
        "/api/v1/auth/setup", json={"token": raw, "new_password": _NEW_PASSWORD}
    )

    body = response.json()
    assert response.status_code == HTTPStatus.OK
    assert body["user"] == {
        "id": str(trainer.id),
        "email": "coach-t@example.com",
        "role": "trainer",
        "status": "active",
        "email_verified": True,
        "must_change_password": False,
    }
    assert body["trainer_id"] == str(trainer.id)
    audit = await read(db_session, lambda s: s.scalars(select(AuditLog.action)))
    assert list(audit) == ["trainer.setup_completed"]


async def test__password_reset__job_carries_only_row_id_and_ciphertext_is_dropped_when_spent(
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    job_queue: InMemoryJobQueue,
    settings: Settings,
) -> None:
    await create_user(db_session, hasher, email="known@example.com")
    await client.post(f"{_RESET}/request", json={"email": "known@example.com"})
    ott_id = await sent_ott_id(job_queue, JobName.SEND_PASSWORD_RESET)
    token = await reveal_token(db_session, settings, job_queue, JobName.SEND_PASSWORD_RESET)

    await client.post(f"{_RESET}/confirm", json={"token": token, "new_password": _NEW_PASSWORD})

    assert [item.kwargs for item in job_queue.sent] == [{"ott_id": str(ott_id)}]
    assert await delivery_ciphertext_of(db_session, ott_id) is None


async def test__password_reset__rejects_password_derived_from_email_and_disabled_account(
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    job_queue: InMemoryJobQueue,
    settings: Settings,
) -> None:
    user = await create_user(db_session, hasher, email="zubokroman77@example.com")
    await client.post(f"{_RESET}/request", json={"email": "zubokroman77@example.com"})
    token = await reveal_token(db_session, settings, job_queue, JobName.SEND_PASSWORD_RESET)

    derived = await client.post(
        f"{_RESET}/confirm", json={"token": token, "new_password": "zubokroman77@example.com"}
    )
    async with db_session.begin():
        (await db_session.get_one(type(user), user.id)).status = UserStatus.INACTIVE
    disabled = await client.post(
        f"{_RESET}/confirm", json={"token": token, "new_password": _NEW_PASSWORD}
    )

    assert derived.json()["error_code"] == "WEAK_PASSWORD"
    assert disabled.json()["error_code"] == "TOKEN_INVALID"
