from http import HTTPStatus

from httpx import AsyncClient
from pytest import mark
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.errors import ErrorCode
from src.core.security import PasswordHasher
from src.models.enums import Role
from src.models.identity import Profile
from tests.conftest import STRONG_PASSWORD
from tests.e2e.conftest import bearer
from tests.helpers import create_player_profile, create_user

pytestmark = mark.integration

_ME = "/api/v1/me"
_NEW_PASSWORD = "another-strong-passphrase-77"


async def _login(
    client: AsyncClient, email: str, password: str = STRONG_PASSWORD
) -> dict[str, str]:
    response = await client.post(
        "/api/v1/auth/login", json={"identifier": email, "password": password}
    )
    tokens: dict[str, str] = response.json()
    return tokens


async def test__me__returns_user_and_profile(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    user = await create_user(db_session, hasher, email="player@example.com")
    login = await _login(client, "player@example.com")

    response = await client.get(_ME, headers=bearer(login["access_token"]))

    assert response.status_code == HTTPStatus.OK
    assert response.json() == {
        "user": {
            "id": str(user.id),
            "email": "player@example.com",
            "role": "player",
            "status": "active",
            "email_verified": False,
            "must_change_password": False,
        },
        "profile": {
            "first_name": "Test",
            "last_name": "User",
            "phone": None,
            "school": None,
            "timezone": "UTC",
            "avatar_url": None,
        },
        "trainer_id": None,
        "impersonated_by": None,
    }


@mark.parametrize(("method", "body"), [("GET", None), ("PATCH", {"school": "North"})])
async def test__me__user_without_profile_row_is_not_found(
    method: str,
    body: dict[str, str] | None,
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
) -> None:
    user = await create_user(db_session, hasher, email="player@example.com")
    headers = bearer((await _login(client, "player@example.com"))["access_token"])
    # The service creates both rows together: only damaged data reaches this state.
    async with db_session.begin():
        await db_session.execute(delete(Profile).where(Profile.user_id == user.id))

    response = await client.request(method, _ME, json=body, headers=headers)

    assert response.status_code == HTTPStatus.NOT_FOUND
    assert response.json()["error_code"] == ErrorCode.NOT_FOUND


async def test__me__requires_authentication(client: AsyncClient) -> None:
    assert (await client.get(_ME)).status_code == HTTPStatus.UNAUTHORIZED


async def test__me_patch__updates_present_fields_and_clears_explicit_nulls(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    await create_user(db_session, hasher, email="player@example.com")
    headers = bearer((await _login(client, "player@example.com"))["access_token"])
    await client.patch(
        _ME,
        json={"phone": "+375291112233", "school": "School 5", "first_name": "Ann"},
        headers=headers,
    )

    omitted = await client.patch(_ME, json={"timezone": "Europe/Minsk"}, headers=headers)
    cleared = await client.patch(_ME, json={"phone": None}, headers=headers)

    assert omitted.json()["profile"]["phone"] == "+375291112233"  # omitted field unchanged
    assert omitted.json()["profile"]["timezone"] == "Europe/Minsk"
    assert cleared.json()["profile"] == {
        "first_name": "Ann",
        "last_name": "User",
        "phone": None,
        "school": "School 5",
        "timezone": "Europe/Minsk",
        "avatar_url": None,
    }


async def test__me_patch__empty_body_changes_nothing(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    await create_user(db_session, hasher, email="player@example.com")
    headers = bearer((await _login(client, "player@example.com"))["access_token"])
    seeded = await client.patch(
        _ME, json={"phone": "+375291112233", "school": "School 5"}, headers=headers
    )
    before = await client.get(_ME, headers=headers)
    assert seeded.status_code == HTTPStatus.OK
    assert before.json()["profile"]["phone"] == "+375291112233"
    assert before.json()["profile"]["school"] == "School 5"

    response = await client.patch(_ME, json={}, headers=headers)

    assert response.status_code == HTTPStatus.OK
    assert response.json() == before.json()


async def test__me_patch__rejects_forbidden_fields_and_bad_timezone(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    await create_user(db_session, hasher, email="player@example.com")
    headers = bearer((await _login(client, "player@example.com"))["access_token"])

    responses = [
        await client.patch(_ME, json=body, headers=headers)
        for body in (
            {"role": "super_admin"},
            {"email": "x@example.com"},
            {"timezone": "Mars/Base"},
        )
    ]

    assert [response.status_code for response in responses] == [HTTPStatus.UNPROCESSABLE_ENTITY] * 3


@mark.parametrize("field_name", ["first_name", "last_name", "timezone"])
async def test__me_patch__rejects_null_for_required_field(
    field_name: str,
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
) -> None:
    await create_user(db_session, hasher, email="player@example.com")
    headers = bearer((await _login(client, "player@example.com"))["access_token"])

    response = await client.patch(_ME, json={field_name: None}, headers=headers)

    expected_details = [
        {
            "field": field_name,
            "message": f"Value error, {field_name} cannot be null",
            "code": "value_error",
        }
    ]

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert response.json()["details"] == expected_details


async def test__me_patch__is_blocked_while_password_change_is_required(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    await create_user(
        db_session, hasher, email="t@example.com", role=Role.TRAINER, must_change_password=True
    )
    headers = bearer((await _login(client, "t@example.com"))["access_token"])

    patch = await client.patch(_ME, json={"school": "x"}, headers=headers)
    read = await client.get(_ME, headers=headers)

    assert (patch.status_code, patch.json()["error_code"]) == (
        HTTPStatus.FORBIDDEN,
        "PASSWORD_CHANGE_REQUIRED",
    )
    assert read.status_code == HTTPStatus.OK


async def test__me_password__changes_password_clears_flag_and_keeps_callers_session(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    await create_user(
        db_session, hasher, email="t@example.com", role=Role.TRAINER, must_change_password=True
    )
    this_session = await _login(client, "t@example.com")
    other_session = await _login(client, "t@example.com")
    headers = bearer(this_session["access_token"])

    response = await client.post(
        f"{_ME}/password",
        json={"current_password": STRONG_PASSWORD, "new_password": _NEW_PASSWORD},
        headers=headers,
    )
    kept = await client.post(
        "/api/v1/auth/refresh", json={"refresh_token": this_session["refresh_token"]}
    )
    dropped = await client.post(
        "/api/v1/auth/refresh", json={"refresh_token": other_session["refresh_token"]}
    )
    gated_now_open = await client.patch(_ME, json={"school": "x"}, headers=headers)
    relogin = await client.post(
        "/api/v1/auth/login", json={"identifier": "t@example.com", "password": _NEW_PASSWORD}
    )

    assert response.status_code == HTTPStatus.NO_CONTENT
    assert kept.status_code == HTTPStatus.OK
    assert dropped.json()["error_code"] == "REFRESH_INVALID"
    assert gated_now_open.status_code == HTTPStatus.OK  # cache was invalidated, flag cleared
    assert relogin.status_code == HTTPStatus.OK


async def test__me_password__wrong_current_password_and_weak_new_password(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    await create_user(db_session, hasher, email="player@example.com")
    headers = bearer((await _login(client, "player@example.com"))["access_token"])

    wrong = await client.post(
        f"{_ME}/password",
        json={"current_password": "nope-nope-nope-1", "new_password": _NEW_PASSWORD},
        headers=headers,
    )
    weak = await client.post(
        f"{_ME}/password",
        json={"current_password": STRONG_PASSWORD, "new_password": "password1234"},
        headers=headers,
    )

    assert (wrong.status_code, wrong.json()["error_code"]) == (
        HTTPStatus.UNAUTHORIZED,
        "INVALID_CREDENTIALS",
    )
    assert (weak.status_code, weak.json()["error_code"]) == (
        HTTPStatus.UNPROCESSABLE_ENTITY,
        "WEAK_PASSWORD",
    )


async def test__me_password__wrong_current_password_counts_toward_five_per_minute(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    await create_user(db_session, hasher, email="player@example.com")
    headers = bearer((await _login(client, "player@example.com"))["access_token"])
    body = {"current_password": "nope-nope-nope-1", "new_password": _NEW_PASSWORD}

    statuses = [
        (await client.post(f"{_ME}/password", json=body, headers=headers)).status_code
        for _ in range(6)
    ]

    assert statuses == [HTTPStatus.UNAUTHORIZED] * 5 + [HTTPStatus.TOO_MANY_REQUESTS]


async def test__me_password__successful_changes_do_not_count_toward_the_limit(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    await create_user(db_session, hasher, email="player@example.com")
    headers = bearer((await _login(client, "player@example.com"))["access_token"])
    passwords = [STRONG_PASSWORD, _NEW_PASSWORD] * 3

    statuses = []
    for current, new in zip(passwords, passwords[1:] + [STRONG_PASSWORD], strict=True):
        response = await client.post(
            f"{_ME}/password",
            json={"current_password": current, "new_password": new},
            headers=headers,
        )
        statuses.append(response.status_code)

    assert statuses == [HTTPStatus.NO_CONTENT] * 6


@mark.parametrize(
    ("body", "status"),
    [
        ({"school": "Hill High", "timezone": "Europe/Warsaw"}, HTTPStatus.OK),
        ({"phone": "+15550000000"}, HTTPStatus.FORBIDDEN),
        ({"first_name": "New", "school": "Hill High"}, HTTPStatus.FORBIDDEN),
    ],
)
async def test__update_me__child_may_edit_limited_fields_only(
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    body: dict[str, str],
    status: HTTPStatus,
) -> None:
    parent = await create_user(db_session, hasher, email="parent@example.com")
    child = await create_user(db_session, hasher, email="child@example.com")
    await create_player_profile(db_session, parent, is_dependent=True, login_user=child)
    headers = bearer((await _login(client, "child@example.com"))["access_token"])

    response = await client.patch("/api/v1/me", json=body, headers=headers)

    assert response.status_code == status, response.text
