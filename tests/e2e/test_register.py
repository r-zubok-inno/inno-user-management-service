from http import HTTPStatus
from uuid import uuid4

from httpx import AsyncClient
from pytest import fixture, mark
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.security import PasswordHasher
from src.models.audit import AuditLog
from src.models.identity import User
from src.models.profiles import ShareLink
from tests.conftest import STRONG_PASSWORD
from tests.e2e.conftest import bearer, login
from tests.fakes.camps import FakeCampSubmissionReader
from tests.helpers import (
    create_admin,
    create_player_profile,
    create_share_link,
    create_trainer,
    create_user,
    read,
)

pytestmark = mark.integration

_URL = "/api/v1/auth/register"
_ACCOUNT = {
    "email": "new@example.com",
    "password": STRONG_PASSWORD,
    "first_name": "Nina",
    "last_name": "Player",
    "timezone": "Europe/Minsk",
}


@fixture
async def trainer(db_session: AsyncSession, hasher: PasswordHasher) -> User:
    return await create_trainer(db_session, hasher)


@fixture
async def link(db_session: AsyncSession, trainer: User) -> ShareLink:
    return await create_share_link(db_session, trainer)


async def test__register__anonymous_gets_201_and_a_working_token_for_the_trainer(
    client: AsyncClient, trainer: User, link: ShareLink
) -> None:
    response = await client.post(_URL, params={"share_code": link.code}, json=_ACCOUNT)

    body = response.json()
    me = await client.get("/api/v1/me", headers=bearer(body["access_token"]))
    assert response.status_code == HTTPStatus.CREATED, response.text
    assert (body["trainer_id"], body["user"]["role"]) == (str(trainer.id), "player")
    assert me.status_code == HTTPStatus.OK


async def test__register__signed_in_player_gets_200_without_a_body(
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    trainer: User,
    link: ShareLink,
) -> None:
    await create_user(db_session, hasher, email_verified=True)
    tokens = await login(client, "player@example.com")

    response = await client.post(
        _URL, params={"share_code": link.code}, headers=bearer(tokens["access_token"])
    )

    body = response.json()
    assert response.status_code == HTTPStatus.OK, response.text
    assert (body["trainer_id"], body["already_linked"]) == (str(trainer.id), False)
    assert len(body["linked_player_profile_ids"]) == 1


async def test__register__signed_in_parent_must_list_owned_profiles(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, link: ShareLink
) -> None:
    parent = await create_user(db_session, hasher, email_verified=True)
    await create_player_profile(db_session, parent, display_name="Kid", is_dependent=True)
    tokens = await login(client, "player@example.com")
    headers = bearer(tokens["access_token"])
    params = {"share_code": link.code}

    empty = await client.post(_URL, params=params, headers=headers, json={"player_profile_ids": []})
    omitted = await client.post(_URL, params=params, headers=headers)
    foreign = await client.post(
        _URL, params=params, headers=headers, json={"player_profile_ids": [str(uuid4())]}
    )

    assert empty.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert omitted.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert foreign.status_code == HTTPStatus.NOT_FOUND


async def test__register__existing_email_is_409_with_the_next_action(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, link: ShareLink
) -> None:
    await create_user(db_session, hasher, email=_ACCOUNT["email"])

    response = await client.post(_URL, params={"share_code": link.code}, json=_ACCOUNT)

    body = response.json()
    assert response.status_code == HTTPStatus.CONFLICT
    assert (body["error_code"], body["details"]) == (
        "ACCOUNT_EXISTS",
        {"action": "login_then_redeem"},
    )


@mark.parametrize(
    "payload",
    [
        None,
        {"email": "new@example.com"},
        {**_ACCOUNT, "role": "trainer"},
        {**_ACCOUNT, "timezone": "Mars/Olympus"},
        {**_ACCOUNT, "player_profile_ids": []},
    ],
)
async def test__register__invalid_anonymous_body_is_422(
    client: AsyncClient, link: ShareLink, payload: dict[str, object] | None
) -> None:
    response = await client.post(_URL, params={"share_code": link.code}, json=payload)

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert response.json()["error_code"] == "VALIDATION_ERROR"


async def test__register__signed_in_caller_may_not_send_account_fields(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, link: ShareLink
) -> None:
    await create_user(db_session, hasher, email_verified=True)
    tokens = await login(client, "player@example.com")

    response = await client.post(
        _URL,
        params={"share_code": link.code},
        json=_ACCOUNT,
        headers=bearer(tokens["access_token"]),
    )

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY


@mark.parametrize("authorization", ["Bearer not-a-token", "Basic abc", ""])
async def test__register__bad_credentials_never_fall_back_to_anonymous(
    client: AsyncClient, link: ShareLink, authorization: str
) -> None:
    response = await client.post(
        _URL,
        params={"share_code": link.code},
        json=_ACCOUNT,
        headers={"Authorization": authorization},
    )

    assert response.status_code == HTTPStatus.UNAUTHORIZED


@mark.parametrize(
    ("params", "status", "error_code"),
    [
        ({}, HTTPStatus.UNPROCESSABLE_ENTITY, "VALIDATION_ERROR"),
        ({"share_code": "a" * 40}, HTTPStatus.NOT_FOUND, "SHARE_LINK_INVALID"),
        (
            {"camp_submission_id": "00000000-0000-0000-0000-000000000001"},
            HTTPStatus.BAD_GATEWAY,
            "NOT_AVAILABLE",
        ),
    ],
)
async def test__register__query_rules(
    client: AsyncClient, params: dict[str, str], status: HTTPStatus, error_code: str
) -> None:
    response = await client.post(_URL, params=params, json=_ACCOUNT)

    assert (response.status_code, response.json()["error_code"]) == (status, error_code)


async def test__register__camp_submission_is_checked_by_the_reader(
    client: AsyncClient, camp_reader: FakeCampSubmissionReader
) -> None:
    submission_id = uuid4()

    await client.post(_URL, params={"camp_submission_id": str(submission_id)}, json=_ACCOUNT)

    assert camp_reader.calls == [submission_id]


async def test__register__forced_password_change_blocks_redemption(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, link: ShareLink
) -> None:
    await create_user(db_session, hasher, email_verified=True, must_change_password=True)
    tokens = await login(client, "player@example.com")

    response = await client.post(
        _URL, params={"share_code": link.code}, headers=bearer(tokens["access_token"])
    )

    assert (response.status_code, response.json()["error_code"]) == (
        HTTPStatus.FORBIDDEN,
        "PASSWORD_CHANGE_REQUIRED",
    )


async def test__register__impersonated_redemption_is_audited_with_the_admin(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, link: ShareLink
) -> None:
    admin = await create_admin(db_session, hasher)
    player = await create_user(db_session, hasher, email_verified=True)
    admin_tokens = await login(client, "admin@example.com")
    impersonation = await client.post(
        f"/api/v1/admin/users/{player.id}/impersonate",
        json={"reason": "support ticket 4711"},
        headers=bearer(admin_tokens["access_token"]),
    )

    response = await client.post(
        _URL,
        params={"share_code": link.code},
        headers=bearer(impersonation.json()["access_token"]),
    )

    async def redemptions(session: AsyncSession) -> list[AuditLog]:
        statement = select(AuditLog).where(AuditLog.action == "share_link.redeemed")
        return list((await session.execute(statement)).scalars())

    rows = await read(db_session, redemptions)
    assert response.status_code == HTTPStatus.OK, response.text
    assert [(row.actor_user_id, row.act_user_id) for row in rows] == [(player.id, admin.id)]


@mark.parametrize("signed_in", [False, True])
async def test__register__eleventh_call_per_ip_in_a_minute_is_429(
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    link: ShareLink,
    signed_in: bool,
) -> None:
    headers: dict[str, str] = {}
    if signed_in:
        await create_user(db_session, hasher, email_verified=True)
        headers = bearer((await login(client, "player@example.com"))["access_token"])
    params = {"share_code": "a" * 40}  # refused cheaply, still counted

    allowed = [
        await client.post(
            _URL, params=params, json=None if signed_in else _ACCOUNT, headers=headers
        )
        for _ in range(10)
    ]
    refused = await client.post(_URL, params=params, headers=headers)

    assert {response.status_code for response in allowed} == {HTTPStatus.NOT_FOUND}
    assert refused.status_code == HTTPStatus.TOO_MANY_REQUESTS
    assert refused.json()["error_code"] == "RATE_LIMITED"
    assert 1 <= int(refused.headers["Retry-After"]) <= 60
