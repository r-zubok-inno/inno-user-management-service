from http import HTTPMethod, HTTPStatus
from uuid import uuid4

from httpx import AsyncClient
from pytest import mark
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.middleware import REQUEST_ID_HEADER
from src.core.config import Settings
from src.core.security import PasswordHasher, hmac_hash
from src.models.audit import AuditLog
from src.models.enums import UserStatus
from src.models.identity import User
from src.models.profiles import CoachProfile
from src.services.factory import ServiceBuilder
from tests.e2e.conftest import bearer, login
from tests.helpers import create_admin, create_coach, create_trainer, create_user, make_ctx, read

pytestmark = mark.integration

_OWN = "/api/v1/me/coach-profile"
_ROSTER = "/api/v1/trainer/coaches"
_PUBLIC = "/api/v1/public/coaches"
_EDITS = {
    "bio": "Ex pro",
    "credentials": "MSc",
    "certifications": [{"name": "ITF 1", "issuer": "ITF", "year": 2020}],
    "is_public": True,
}


async def test__coaches_api__own_profile_public_view_roster_and_deactivation(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    trainer = await create_trainer(db_session, hasher)
    coach, row = await create_coach(db_session, hasher, trainer)
    coach_headers = bearer((await login(client, coach.email))["access_token"])
    trainer_headers = bearer((await login(client, trainer.email))["access_token"])

    row_id, coach_id, trainer_id = str(row.id), str(coach.id), str(trainer.id)
    coach_email = coach.email  # later rollbacks expire the ORM objects
    patched = await client.patch(_OWN, json=_EDITS, headers=coach_headers)
    own = await client.get(_OWN, headers=coach_headers)
    public = await client.get(f"{_PUBLIC}/{row_id}")
    roster = await client.get(_ROSTER, headers=trainer_headers)
    deactivated = await client.post(f"{_ROSTER}/{row_id}/deactivate", headers=trainer_headers)
    again = await client.post(f"{_ROSTER}/{row_id}/deactivate", headers=trainer_headers)
    own_after = await client.get(_OWN, headers=coach_headers)
    public_after = await client.get(f"{_PUBLIC}/{row_id}")
    tokens = await login(client, coach_email)
    switched = await client.post(
        "/api/v1/auth/switch-context",
        json={"trainer_id": trainer_id, "refresh_token": tokens["refresh_token"]},
        headers=bearer(tokens["access_token"]),
    )

    assert patched.status_code == HTTPStatus.OK, patched.text
    assert own.json() == patched.json()
    assert own.json() == _EDITS | {
        "id": row_id,
        "trainer_id": trainer_id,
        "is_active": True,
        "joined_at": own.json()["joined_at"],
    }
    assert public.json() == {
        "id": row_id,
        "display_name": "Test User",
        "bio": "Ex pro",
        "credentials": "MSc",
        "certifications": _EDITS["certifications"],
        "trainer_business_name": "Acme Tennis",
    }
    summary = {
        "id": row_id,
        "user_id": coach_id,
        "display_name": "Test User",
        "is_active": True,
        "is_public": True,
        "joined_at": own.json()["joined_at"],
    }
    assert roster.json() == {"items": [summary], "next_cursor": None}
    assert (deactivated.status_code, deactivated.json()) == (
        HTTPStatus.OK,
        summary | {"is_active": False},
    )
    assert (again.status_code, again.json()["error_code"]) == (
        HTTPStatus.CONFLICT,
        "INVALID_STATE_TRANSITION",
    )
    assert own_after.status_code == HTTPStatus.NOT_FOUND
    assert public_after.status_code == HTTPStatus.NOT_FOUND
    assert (switched.status_code, switched.json()["error_code"]) == (
        HTTPStatus.NOT_FOUND,
        "CONTEXT_NOT_LINKED",
    )


@mark.parametrize("is_active", [True, False])
async def test__coaches_api__roster_filters_by_is_active(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, is_active: bool
) -> None:
    trainer = await create_trainer(db_session, hasher)
    row_ids = {}
    for state in (True, False):
        _, row = await create_coach(
            db_session, hasher, trainer, email=f"{state}@example.com", is_active=state
        )
        row_ids[state] = str(row.id)
    headers = bearer((await login(client, trainer.email))["access_token"])

    response = await client.get(_ROSTER, params={"is_active": is_active}, headers=headers)

    assert response.status_code == HTTPStatus.OK, response.text
    assert [item["id"] for item in response.json()["items"]] == [row_ids[is_active]]


async def test__coaches_api__impersonated_deactivation_is_attributed_to_the_admin(
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    builder: ServiceBuilder,
    settings: Settings,
) -> None:
    admin = await create_admin(db_session, hasher)
    trainer = await create_trainer(db_session, hasher)
    _, row = await create_coach(db_session, hasher, trainer)
    started = await builder.impersonation().start(
        admin_id=admin.id, target_id=trainer.id, reason="support ticket", ctx=make_ctx()
    )
    request_id = "req-deactivate-1"

    response = await client.post(
        f"{_ROSTER}/{row.id}/deactivate",
        headers=bearer(started.tokens.access_token) | {REQUEST_ID_HEADER: request_id},
    )

    entry = await read(
        db_session,
        lambda s: s.scalar(select(AuditLog).where(AuditLog.action == "coach.deactivated")),
    )
    assert response.status_code == HTTPStatus.OK, response.text
    assert entry is not None
    assert (entry.actor_user_id, entry.act_user_id, entry.request_id, entry.ip_hash) == (
        trainer.id,
        admin.id,
        request_id,
        hmac_hash("127.0.0.1", settings.hash_salt.get_secret_value()),
    )


@mark.parametrize("hidden_by", ["not_public", "coach_suspended", "trainer_suspended", "unknown"])
async def test__coaches_api__public_profile_is_hidden(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, hidden_by: str
) -> None:
    trainer = await create_trainer(db_session, hasher)
    coach, row = await create_coach(db_session, hasher, trainer)
    async with db_session.begin():
        await db_session.execute(update(CoachProfile).values(is_public=hidden_by != "not_public"))
        suspended = {"coach_suspended": coach.id, "trainer_suspended": trainer.id}.get(hidden_by)
        if suspended is not None:
            await db_session.execute(
                update(User).where(User.id == suspended).values(status=UserStatus.INACTIVE)
            )
    coach_id = uuid4() if hidden_by == "unknown" else row.id

    response = await client.get(f"{_PUBLIC}/{coach_id}")

    assert (response.status_code, response.json()["error_code"]) == (
        HTTPStatus.NOT_FOUND,
        "NOT_FOUND",
    )


@mark.parametrize(
    "body",
    [
        {"is_public": None},
        {"certifications": None},
        {"certifications": [{"issuer": "ITF"}]},
        {"certifications": [{"name": "x", "year": 1900}]},
        {"certifications": [{"name": "x", "extra": 1}]},
        {"certifications": [{"name": "x\u0000"}]},
        {"bio": "x" * 2001},
        {"trainer_id": "00000000-0000-0000-0000-000000000000"},
    ],
)
async def test__coaches_api__invalid_update_is_rejected(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, body: dict[str, object]
) -> None:
    trainer = await create_trainer(db_session, hasher)
    coach, _ = await create_coach(db_session, hasher, trainer)
    headers = bearer((await login(client, coach.email))["access_token"])

    response = await client.patch(_OWN, json=body, headers=headers)

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY


@mark.parametrize(
    ("role_email", "method", "path"),
    [
        ("player@example.com", HTTPMethod.GET, _OWN),
        ("coach@example.com", HTTPMethod.GET, _ROSTER),
        ("coach@example.com", HTTPMethod.POST, f"{_ROSTER}/{uuid4()}/deactivate"),
    ],
)
async def test__coaches_api__wrong_role_is_forbidden(
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    role_email: str,
    method: HTTPMethod,
    path: str,
) -> None:
    trainer = await create_trainer(db_session, hasher)
    await create_coach(db_session, hasher, trainer)
    await create_user(db_session, hasher, email="player@example.com")
    headers = bearer((await login(client, role_email))["access_token"])

    response = await client.request(method, path, headers=headers)

    assert response.status_code == HTTPStatus.FORBIDDEN
