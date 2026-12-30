from datetime import datetime, timedelta
from http import HTTPStatus
from uuid import uuid4

from httpx import AsyncClient
from pytest import mark
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.state import AppState
from src.core.errors import ErrorCode
from src.core.security import AccessTokenCodec, PasswordHasher
from src.main import create_app
from src.models.enums import UserStatus
from src.models.identity import User
from tests.e2e.conftest import bearer, login
from tests.fakes.clock import FrozenClock
from tests.helpers import app_routes, audit_rows, create_admin, create_trainer, create_user

pytestmark = mark.integration

_IMPERSONATE = "/api/v1/admin/users/{user_id}/impersonate"
_EXIT = "/api/v1/auth/impersonation/exit"
_REASON = {"reason": "support ticket 4711"}


async def _admin_headers(client: AsyncClient) -> dict[str, str]:
    return bearer((await login(client, "admin@example.com"))["access_token"])


async def test__impersonate__returns_token_pair_with_act_and_session_fields(
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    codec: AccessTokenCodec,
    clock: FrozenClock,
) -> None:
    admin = await create_admin(db_session, hasher)
    target = await create_user(db_session, hasher, email="player@example.com")

    response = await client.post(
        _IMPERSONATE.format(user_id=target.id), json=_REASON, headers=await _admin_headers(client)
    )

    body = response.json()
    claims = codec.decode(body["access_token"])
    assert response.status_code == HTTPStatus.OK
    assert (claims.user_id, claims.act) == (target.id, admin.id)
    assert body["target_user_id"] == str(target.id)
    assert datetime.fromisoformat(body["expires_at"]) == clock.now() + timedelta(minutes=60)
    assert body["token_type"] == "bearer"


async def test__impersonate__then_me_then_exit_then_me_is_expired(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    admin = await create_admin(db_session, hasher)
    target = await create_user(db_session, hasher, email="player@example.com")
    started = (
        await client.post(
            _IMPERSONATE.format(user_id=target.id),
            json=_REASON,
            headers=await _admin_headers(client),
        )
    ).json()
    headers = bearer(started["access_token"])

    me = await client.get("/api/v1/me", headers=headers)
    exited = await client.post(_EXIT, headers=headers)
    after = await client.get("/api/v1/me", headers=headers)
    refresh = await client.post(
        "/api/v1/auth/refresh", json={"refresh_token": started["refresh_token"]}
    )

    assert (me.status_code, me.json()["impersonated_by"]) == (HTTPStatus.OK, str(admin.id))
    assert exited.status_code == HTTPStatus.NO_CONTENT
    assert after.json()["error_code"] == ErrorCode.IMPERSONATION_EXPIRED
    assert refresh.json()["error_code"] == ErrorCode.REFRESH_INVALID


async def test__impersonate__refresh_keeps_act_and_session_cap(
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    codec: AccessTokenCodec,
    clock: FrozenClock,
) -> None:
    admin = await create_admin(db_session, hasher)
    target = await create_user(db_session, hasher, email="player@example.com")
    started = (
        await client.post(
            _IMPERSONATE.format(user_id=target.id),
            json=_REASON,
            headers=await _admin_headers(client),
        )
    ).json()
    clock.advance(timedelta(minutes=50))

    refreshed = await client.post(
        "/api/v1/auth/refresh", json={"refresh_token": started["refresh_token"]}
    )

    claims = codec.decode(refreshed.json()["access_token"])
    assert refreshed.status_code == HTTPStatus.OK
    assert claims.act == admin.id
    assert claims.expires_at == clock.now() + timedelta(minutes=10)  # capped at session end
    assert refreshed.json()["expires_in"] == 600


async def test__impersonate__refresh_fails_when_the_admin_was_deactivated(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    admin = await create_admin(db_session, hasher)
    target = await create_user(db_session, hasher, email="player@example.com")
    started = (
        await client.post(
            _IMPERSONATE.format(user_id=target.id),
            json=_REASON,
            headers=await _admin_headers(client),
        )
    ).json()
    async with db_session.begin():
        await db_session.execute(
            update(User).where(User.id == admin.id).values(status=UserStatus.INACTIVE)
        )

    refresh = await client.post(
        "/api/v1/auth/refresh", json={"refresh_token": started["refresh_token"]}
    )

    assert refresh.json()["error_code"] == ErrorCode.REFRESH_INVALID


@mark.parametrize(
    ("status", "role_is_admin", "expected_status", "expected_code"),
    [
        (UserStatus.PENDING, False, HTTPStatus.CONFLICT, ErrorCode.TARGET_NOT_ACTIVE),
        (UserStatus.INACTIVE, False, HTTPStatus.CONFLICT, ErrorCode.TARGET_NOT_ACTIVE),
        (UserStatus.DELETED, False, HTTPStatus.CONFLICT, ErrorCode.TARGET_NOT_ACTIVE),
        (UserStatus.ACTIVE, True, HTTPStatus.FORBIDDEN, ErrorCode.CANNOT_IMPERSONATE_ADMIN),
    ],
)
async def test__impersonate__rejected_targets(
    status: UserStatus,
    role_is_admin: bool,
    expected_status: HTTPStatus,
    expected_code: ErrorCode,
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
) -> None:
    await create_admin(db_session, hasher)
    if role_is_admin:
        target = await create_admin(db_session, hasher, email="admin2@example.com")
    else:
        target = await create_user(db_session, hasher, email="t@example.com", status=status)

    response = await client.post(
        _IMPERSONATE.format(user_id=target.id), json=_REASON, headers=await _admin_headers(client)
    )

    assert (response.status_code, response.json()["error_code"]) == (expected_status, expected_code)


async def test__impersonate__unknown_target_404_short_reason_422_non_admin_403(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    await create_admin(db_session, hasher)
    await create_trainer(db_session, hasher)
    target = await create_user(db_session, hasher, email="player@example.com")
    target_id = target.id  # later commits expire ORM instances
    admin_headers = await _admin_headers(client)
    trainer_headers = bearer((await login(client, "trainer@example.com"))["access_token"])

    unknown = await client.post(
        _IMPERSONATE.format(user_id=uuid4()), json=_REASON, headers=admin_headers
    )
    short = await client.post(
        _IMPERSONATE.format(user_id=target_id), json={"reason": "abc"}, headers=admin_headers
    )
    forbidden = await client.post(
        _IMPERSONATE.format(user_id=target_id), json=_REASON, headers=trainer_headers
    )

    assert (unknown.status_code, short.status_code, forbidden.status_code) == (
        HTTPStatus.NOT_FOUND,
        HTTPStatus.UNPROCESSABLE_ENTITY,
        HTTPStatus.FORBIDDEN,
    )


async def test__impersonate__already_impersonating_is_impersonation_forbidden(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    await create_admin(db_session, hasher)
    first = await create_user(db_session, hasher, email="a@example.com")
    second = await create_user(db_session, hasher, email="b@example.com")
    started = (
        await client.post(
            _IMPERSONATE.format(user_id=first.id),
            json=_REASON,
            headers=await _admin_headers(client),
        )
    ).json()

    response = await client.post(
        _IMPERSONATE.format(user_id=second.id),
        json=_REASON,
        headers=bearer(started["access_token"]),
    )

    assert (response.status_code, response.json()["error_code"]) == (
        HTTPStatus.FORBIDDEN,
        ErrorCode.IMPERSONATION_FORBIDDEN,
    )


async def test__exit__token_without_act_is_forbidden(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    await create_admin(db_session, hasher)

    response = await client.post(_EXIT, headers=await _admin_headers(client))

    assert (response.status_code, response.json()["error_code"]) == (
        HTTPStatus.FORBIDDEN,
        ErrorCode.FORBIDDEN,
    )


@mark.parametrize(
    ("minutes", "code"),
    [(60, ErrorCode.IMPERSONATION_EXPIRED), (15, ErrorCode.UNAUTHENTICATED)],
)
async def test__impersonate__expired_access_token_reports_the_session_state(
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    clock: FrozenClock,
    minutes: int,
    code: ErrorCode,
) -> None:
    await create_admin(db_session, hasher)
    target = await create_user(db_session, hasher, email="player@example.com")
    started = await client.post(
        _IMPERSONATE.format(user_id=target.id), json=_REASON, headers=await _admin_headers(client)
    )

    clock.advance(timedelta(minutes=minutes))
    response = await client.get("/api/v1/me", headers=bearer(started.json()["access_token"]))

    assert (response.status_code, response.json()["error_code"]) == (HTTPStatus.UNAUTHORIZED, code)
    assert response.headers["X-Impersonated-By"]  # audited by the middleware


async def test__impersonate__long_expired_token_is_still_audited(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, clock: FrozenClock
) -> None:
    await create_admin(db_session, hasher)
    target = await create_user(db_session, hasher, email="player@example.com")
    started = await client.post(
        _IMPERSONATE.format(user_id=target.id), json=_REASON, headers=await _admin_headers(client)
    )

    clock.advance(timedelta(days=30))
    response = await client.get("/api/v1/me", headers=bearer(started.json()["access_token"]))

    rows = await audit_rows(db_session, "impersonation.request")
    assert response.status_code == HTTPStatus.UNAUTHORIZED
    assert response.headers["X-Impersonated-By"]
    assert [row.metadata_ for row in rows] == [{"method": "GET", "path": "/api/v1/me"}]


@mark.parametrize("must_change_password", [False, True])
async def test__impersonate__every_admin_route_is_403(
    must_change_password: bool,
    client: AsyncClient,
    app_state: AppState,
    db_session: AsyncSession,
    hasher: PasswordHasher,
) -> None:
    await create_admin(db_session, hasher)
    target = await create_user(
        db_session,
        hasher,
        email="player@example.com",
        must_change_password=must_change_password,
    )
    started = await client.post(
        _IMPERSONATE.format(user_id=target.id), json=_REASON, headers=await _admin_headers(client)
    )
    headers = bearer(started.json()["access_token"])
    routes = [
        route
        for route in app_routes(create_app(app_state))
        if route.path.startswith("/api/v1/admin/")
    ]

    answers = {}
    for route in routes:
        path = route.path.replace("{user_id}", str(target.id))
        response = await client.request(route.method, path, headers=headers, json={})
        answers[f"{route.method} {route.path}"] = (
            response.status_code,
            response.json()["error_code"],
        )

    expected = (HTTPStatus.FORBIDDEN, ErrorCode.IMPERSONATION_FORBIDDEN)
    assert answers == dict.fromkeys(answers, expected)
    assert len(answers) == len(routes) > 0
