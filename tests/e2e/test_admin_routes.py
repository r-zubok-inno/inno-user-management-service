from http import HTTPStatus
from uuid import uuid4

from httpx import AsyncClient
from pytest import mark
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.errors import ErrorCode
from src.core.security import PasswordHasher
from src.models.audit import AuditLog
from src.models.enums import UserStatus
from src.models.identity import Profile
from tests.e2e.conftest import bearer, login
from tests.fakes.clock import FrozenClock
from tests.helpers import (
    create_admin,
    create_coach,
    create_player_profile,
    create_trainer,
    create_user,
    link_player,
    read,
)

pytestmark = mark.integration

_USERS = "/api/v1/admin/users"


async def _admin(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> dict[str, str]:
    await create_admin(db_session, hasher)
    return bearer((await login(client, "admin@example.com"))["access_token"])


async def test__admin_users__requires_admin_role_and_authentication(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    await create_trainer(db_session, hasher)
    trainer_headers = bearer((await login(client, "trainer@example.com"))["access_token"])

    anonymous = await client.get(_USERS)
    as_trainer = await client.get(_USERS, headers=trainer_headers)

    assert (anonymous.status_code, as_trainer.status_code, as_trainer.json()["error_code"]) == (
        HTTPStatus.UNAUTHORIZED,
        HTTPStatus.FORBIDDEN,
        ErrorCode.FORBIDDEN,
    )


async def test__admin_users__impersonated_principal_gets_impersonation_forbidden(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    headers = await _admin(client, db_session, hasher)
    target = await create_user(db_session, hasher, email="player@example.com")
    started = (
        await client.post(
            f"{_USERS}/{target.id}/impersonate", json={"reason": "support ticket"}, headers=headers
        )
    ).json()

    response = await client.get(_USERS, headers=bearer(started["access_token"]))

    assert (response.status_code, response.json()["error_code"]) == (
        HTTPStatus.FORBIDDEN,
        ErrorCode.IMPERSONATION_FORBIDDEN,
    )


async def test__admin_users__filters_by_role_status_and_query(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    headers = await _admin(client, db_session, hasher)
    await create_trainer(db_session, hasher)
    await create_user(db_session, hasher, email="anna.smith@example.com")
    await create_user(db_session, hasher, email="old@example.com", status=UserStatus.INACTIVE)

    by_role = await client.get(_USERS, params={"role": "trainer"}, headers=headers)
    by_status = await client.get(_USERS, params={"status": "inactive"}, headers=headers)
    by_query = await client.get(_USERS, params={"query": "smith"}, headers=headers)

    assert [item["email"] for item in by_role.json()["items"]] == ["trainer@example.com"]
    assert [item["email"] for item in by_status.json()["items"]] == ["old@example.com"]
    assert [item["email"] for item in by_query.json()["items"]] == ["anna.smith@example.com"]


async def test__admin_users__query_matches_names_and_treats_percent_literally(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    headers = await _admin(client, db_session, hasher)
    user = await create_user(db_session, hasher, email="x@example.com")
    async with db_session.begin():
        profile = await db_session.get(Profile, user.id)
        assert profile is not None
        profile.first_name, profile.last_name = "Zoltan", "Kovacs"

    by_name = await client.get(_USERS, params={"query": "zoltan kov"}, headers=headers)
    wildcard = await client.get(_USERS, params={"query": "%%"}, headers=headers)

    assert [item["email"] for item in by_name.json()["items"]] == ["x@example.com"]
    assert wildcard.json()["items"] == []


async def test__admin_users__filters_by_trainer_tenant(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, clock: FrozenClock
) -> None:
    headers = await _admin(client, db_session, hasher)
    trainer = await create_trainer(db_session, hasher)
    other = await create_trainer(db_session, hasher, email="other@example.com", slug="other")
    coach, _ = await create_coach(db_session, hasher, trainer)
    parent = await create_user(db_session, hasher, email="parent@example.com")
    kid = await create_player_profile(db_session, parent, is_dependent=True)
    await link_player(db_session, trainer, kid, linked_at=clock.now())
    await create_user(db_session, hasher, email="stranger@example.com")

    response = await client.get(_USERS, params={"trainer_id": str(trainer.id)}, headers=headers)
    other_response = await client.get(_USERS, params={"trainer_id": str(other.id)}, headers=headers)

    assert {item["email"] for item in response.json()["items"]} == {
        "trainer@example.com",
        coach.email,
        "parent@example.com",
    }
    assert [item["email"] for item in other_response.json()["items"]] == ["other@example.com"]


async def test__admin_users__paginates_with_a_keyset_cursor(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    headers = await _admin(client, db_session, hasher)
    for index in range(3):
        await create_user(db_session, hasher, email=f"user{index}@example.com")

    first = (await client.get(_USERS, params={"limit": 2}, headers=headers)).json()
    second = (
        await client.get(
            _USERS, params={"limit": 2, "cursor": first["next_cursor"]}, headers=headers
        )
    ).json()

    emails = [item["email"] for item in first["items"] + second["items"]]
    assert len(emails) == len(set(emails)) == 4  # admin + 3 users
    assert second["next_cursor"] is None


async def test__admin_users__rejects_short_query_and_bad_cursor(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    headers = await _admin(client, db_session, hasher)

    short = await client.get(_USERS, params={"query": "a"}, headers=headers)
    bad_cursor = await client.get(_USERS, params={"cursor": "zzz"}, headers=headers)

    assert (short.status_code, bad_cursor.status_code) == (
        HTTPStatus.UNPROCESSABLE_ENTITY,
        HTTPStatus.UNPROCESSABLE_ENTITY,
    )


async def test__admin_user_detail__returns_trainer_profile_and_404_for_unknown(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    headers = await _admin(client, db_session, hasher)
    trainer = await create_trainer(db_session, hasher)

    found = await client.get(f"{_USERS}/{trainer.id}", headers=headers)
    missing = await client.get(f"{_USERS}/{uuid4()}", headers=headers)

    assert found.json()["trainer_profile"] == {
        "business_name": "Acme Tennis",
        "slug": "acme",
        "address": None,
        "website": None,
        "description": None,
    }
    assert found.json()["coach_profile"] is None
    assert missing.status_code == HTTPStatus.NOT_FOUND


async def test__admin_patch__updates_fields_and_audits_names_only(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    headers = await _admin(client, db_session, hasher)
    user = await create_user(db_session, hasher, email="x@example.com")

    response = await client.patch(
        f"{_USERS}/{user.id}",
        json={"first_name": "Marta", "phone": "+10000000000", "email_verified": True},
        headers=headers,
    )

    async def audit(session: AsyncSession) -> list[dict[str, str | None] | None]:
        rows = await session.execute(
            select(AuditLog.metadata_).where(AuditLog.action == "user.updated_by_admin")
        )
        return list(rows.scalars())

    body = response.json()
    assert (response.status_code, body["first_name"], body["phone"], body["email_verified"]) == (
        HTTPStatus.OK,
        "Marta",
        "+10000000000",
        True,
    )
    assert await read(db_session, audit) == [{"fields": "email_verified,first_name,phone"}]


async def test__admin_patch__null_for_required_field_and_unknown_field_are_422(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    headers = await _admin(client, db_session, hasher)
    user = await create_user(db_session, hasher, email="x@example.com")

    null_name = await client.patch(
        f"{_USERS}/{user.id}", json={"first_name": None}, headers=headers
    )
    role = await client.patch(f"{_USERS}/{user.id}", json={"role": "trainer"}, headers=headers)
    bad_zone = await client.patch(
        f"{_USERS}/{user.id}", json={"timezone": "Mars/Base"}, headers=headers
    )

    assert {null_name.status_code, role.status_code, bad_zone.status_code} == {
        HTTPStatus.UNPROCESSABLE_ENTITY
    }


async def test__admin_patch__erased_user_is_409(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    headers = await _admin(client, db_session, hasher)
    gone = await create_user(
        db_session, hasher, email="gone@example.com", status=UserStatus.DELETED
    )

    response = await client.patch(f"{_USERS}/{gone.id}", json={"first_name": "A"}, headers=headers)

    assert (response.status_code, response.json()["error_code"]) == (
        HTTPStatus.CONFLICT,
        ErrorCode.USER_ERASED,
    )


async def test__admin_patch__unknown_user_is_404(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    headers = await _admin(client, db_session, hasher)

    response = await client.patch(f"{_USERS}/{uuid4()}", json={"first_name": "A"}, headers=headers)

    assert (response.status_code, response.json()["error_code"]) == (
        HTTPStatus.NOT_FOUND,
        ErrorCode.NOT_FOUND,
    )
