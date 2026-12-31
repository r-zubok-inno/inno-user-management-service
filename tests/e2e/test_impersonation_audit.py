from datetime import timedelta
from http import HTTPStatus
from uuid import uuid4

from httpx import ASGITransport, AsyncClient
from pytest import mark
from pytest_mock import MockerFixture
from sqlalchemy import select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.state import AppState
from src.core.errors import ErrorCode
from src.core.security import AccessTokenCodec, PasswordHasher
from src.main import create_app
from src.models.audit import AuditLog
from src.models.enums import Role, UserStatus
from src.models.identity import User
from src.services.factory import ServiceBuilder
from tests.e2e.conftest import bearer, login
from tests.fakes.clock import FrozenClock
from tests.helpers import audit_rows, create_admin, create_user, make_ctx, read

pytestmark = mark.integration

_ME = "/api/v1/me"
_REFRESH = "/api/v1/auth/refresh"
_EXIT = "/api/v1/auth/impersonation/exit"


async def _audit_rows(session: AsyncSession) -> list[AuditLog]:
    async def query(inner: AsyncSession) -> list[AuditLog]:
        statement = select(AuditLog).where(AuditLog.action == "impersonation.request")
        return list((await inner.execute(statement)).scalars())

    return await read(session, query)


async def test__impersonation_audit__request_is_audited_before_handler_and_header_is_set(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, builder: ServiceBuilder
) -> None:
    admin = await create_admin(db_session, hasher)
    target = await create_user(db_session, hasher, email="player@example.com")
    started = await builder.impersonation().start(
        admin_id=admin.id, target_id=target.id, reason="support ticket", ctx=make_ctx()
    )

    response = await client.get(_ME, headers=bearer(started.tokens.access_token))

    rows = await _audit_rows(db_session)
    assert response.status_code == HTTPStatus.OK
    assert response.headers["X-Impersonated-By"] == str(admin.id)
    assert response.json()["impersonated_by"] == str(admin.id)
    assert [(r.actor_user_id, r.act_user_id, r.target_id, r.metadata_) for r in rows] == [
        (target.id, admin.id, target.id, {"method": "GET", "path": _ME})
    ]


@mark.parametrize(
    "authorization",
    ["Bearer  {token}", "bearer    {token}", "Bearer \t{token}"],
)
async def test__impersonation_audit__extra_whitespace_after_scheme_is_still_audited(
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    builder: ServiceBuilder,
    authorization: str,
) -> None:
    admin = await create_admin(db_session, hasher)
    target = await create_user(db_session, hasher, email="player@example.com")
    admin_id = admin.id
    started = await builder.impersonation().start(
        admin_id=admin.id, target_id=target.id, reason="support ticket", ctx=make_ctx()
    )
    header = authorization.format(token=started.tokens.access_token)

    response = await client.get(_ME, headers={"Authorization": header})

    rows = await _audit_rows(db_session)
    assert response.status_code == HTTPStatus.OK
    assert response.headers["X-Impersonated-By"] == str(admin_id)
    assert [(row.act_user_id, row.metadata_) for row in rows] == [
        (admin_id, {"method": "GET", "path": _ME})
    ]


async def test__impersonation_audit__plain_token_is_not_audited_and_has_no_header(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, codec: AccessTokenCodec
) -> None:
    user = await create_user(db_session, hasher)
    token = codec.issue(user_id=user.id, role=Role.PLAYER, trainer_id=None, family_id=uuid4())

    response = await client.get(_ME, headers=bearer(token))

    assert "X-Impersonated-By" not in response.headers
    assert await _audit_rows(db_session) == []


async def test__impersonation_audit__forged_token_is_not_audited(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    response = await client.get(_ME, headers=bearer("not-a-jwt"))

    assert response.status_code == HTTPStatus.UNAUTHORIZED
    assert await _audit_rows(db_session) == []


async def test__impersonation_audit__write_failure_returns_503_and_skips_handler(
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    builder: ServiceBuilder,
    mocker: MockerFixture,
) -> None:
    admin = await create_admin(db_session, hasher)
    target = await create_user(db_session, hasher, email="player@example.com")
    admin_id = str(admin.id)
    started = await builder.impersonation().start(
        admin_id=admin.id, target_id=target.id, reason="support ticket", ctx=make_ctx()
    )
    mocker.patch("src.api.impersonation.AuditService.record", side_effect=SQLAlchemyError("down"))
    handler = mocker.patch("src.api.v1.me.routes.ProfileService.get_me", create=True)

    response = await client.get(_ME, headers=bearer(started.tokens.access_token))

    assert response.status_code == HTTPStatus.SERVICE_UNAVAILABLE
    assert response.json()["error_code"] == ErrorCode.AUDIT_UNAVAILABLE
    assert response.headers["X-Impersonated-By"] == admin_id
    handler.assert_not_called()


async def test__impersonation_audit__unhandled_error_response_has_the_header(
    app_state: AppState,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    builder: ServiceBuilder,
    mocker: MockerFixture,
) -> None:
    admin = await create_admin(db_session, hasher)
    target = await create_user(db_session, hasher, email="player@example.com")
    admin_id = str(admin.id)
    started = await builder.impersonation().start(
        admin_id=admin.id, target_id=target.id, reason="support ticket", ctx=make_ctx()
    )
    mocker.patch("src.services.profile.ProfileService.get_me", side_effect=RuntimeError("boom"))
    # The shared client re-raises server errors; this one returns the rendered 500.
    transport = ASGITransport(app=create_app(app_state), raise_app_exceptions=False)

    async with AsyncClient(transport=transport, base_url="http://test") as http:
        response = await http.get(_ME, headers=bearer(started.tokens.access_token))

    assert response.status_code == HTTPStatus.INTERNAL_SERVER_ERROR
    assert response.headers["X-Impersonated-By"] == admin_id


async def test__impersonation_audit__ordinary_unhandled_error_response_has_no_header(
    app_state: AppState,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    builder: ServiceBuilder,
    mocker: MockerFixture,
) -> None:
    await create_user(db_session, hasher, email="player@example.com")
    mocker.patch("src.services.profile.ProfileService.get_me", side_effect=RuntimeError("boom"))
    transport = ASGITransport(app=create_app(app_state), raise_app_exceptions=False)

    async with AsyncClient(transport=transport, base_url="http://test") as http:
        tokens = await login(http, "player@example.com")
        response = await http.get(_ME, headers=bearer(tokens["access_token"]))

    assert response.status_code == HTTPStatus.INTERNAL_SERVER_ERROR
    # The body proves the renderer ran: its own crash would also give a bare 500.
    assert response.json()["error_code"] == ErrorCode.INTERNAL_ERROR
    assert "X-Impersonated-By" not in response.headers


async def test__impersonation_audit__refresh_is_audited_and_header_is_set(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, builder: ServiceBuilder
) -> None:
    admin = await create_admin(db_session, hasher)
    target = await create_user(db_session, hasher, email="player@example.com")
    admin_id, target_id = admin.id, target.id
    started = await builder.impersonation().start(
        admin_id=admin_id, target_id=target_id, reason="support ticket", ctx=make_ctx()
    )

    response = await client.post(_REFRESH, json={"refresh_token": started.tokens.refresh_token})

    rows = await _audit_rows(db_session)
    assert response.status_code == HTTPStatus.OK
    assert response.headers["X-Impersonated-By"] == str(admin_id)
    assert [(r.actor_user_id, r.act_user_id, r.target_id, r.metadata_) for r in rows] == [
        (target_id, admin_id, target_id, {"method": "POST", "path": _REFRESH})
    ]


async def test__impersonation_audit__replayed_refresh_is_audited_again(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, builder: ServiceBuilder
) -> None:
    admin = await create_admin(db_session, hasher)
    target = await create_user(db_session, hasher, email="player@example.com")
    admin_id = admin.id
    started = await builder.impersonation().start(
        admin_id=admin_id, target_id=target.id, reason="support ticket", ctx=make_ctx()
    )
    body = {"refresh_token": started.tokens.refresh_token}

    await client.post(_REFRESH, json=body)
    replayed = await client.post(_REFRESH, json=body)

    rows = await _audit_rows(db_session)
    assert replayed.headers["X-Impersonated-By"] == str(admin_id)
    assert [row.act_user_id for row in rows] == [admin_id, admin_id]


async def test__impersonation_audit__ordinary_refresh_is_not_audited(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    await create_user(db_session, hasher, email="player@example.com")
    tokens = await login(client, "player@example.com")

    response = await client.post(_REFRESH, json={"refresh_token": tokens["refresh_token"]})

    assert response.status_code == HTTPStatus.OK
    assert "X-Impersonated-By" not in response.headers
    assert await _audit_rows(db_session) == []


async def test__impersonation_audit__refresh_audit_failure_keeps_the_token_unused(
    app_state: AppState,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    builder: ServiceBuilder,
    clock: FrozenClock,
    mocker: MockerFixture,
) -> None:
    admin = await create_admin(db_session, hasher)
    target = await create_user(db_session, hasher, email="player@example.com")
    started = await builder.impersonation().start(
        admin_id=admin.id, target_id=target.id, reason="support ticket", ctx=make_ctx()
    )
    body = {"refresh_token": started.tokens.refresh_token}
    record = mocker.patch(
        "src.services.auth.AuditService.record", side_effect=SQLAlchemyError("down")
    )
    transport = ASGITransport(app=create_app(app_state), raise_app_exceptions=False)

    async with AsyncClient(transport=transport, base_url="http://test") as http:
        failed = await http.post(_REFRESH, json=body)
        mocker.stop(record)
        clock.advance(timedelta(seconds=30))  # past the grace window: a consumed token is reuse
        retried = await http.post(_REFRESH, json=body)

    assert failed.status_code == HTTPStatus.INTERNAL_SERVER_ERROR
    assert retried.status_code == HTTPStatus.OK


async def test__impersonation_audit__refused_refresh_of_closed_session_is_not_audited(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, builder: ServiceBuilder
) -> None:
    admin = await create_admin(db_session, hasher)
    target = await create_user(db_session, hasher, email="player@example.com")
    started = await builder.impersonation().start(
        admin_id=admin.id, target_id=target.id, reason="support ticket", ctx=make_ctx()
    )
    exited = await client.post(_EXIT, headers=bearer(started.tokens.access_token))
    rows_before = await _audit_rows(db_session)

    response = await client.post(_REFRESH, json={"refresh_token": started.tokens.refresh_token})

    assert exited.status_code == HTTPStatus.NO_CONTENT
    assert response.status_code == HTTPStatus.UNAUTHORIZED
    assert response.json()["error_code"] == ErrorCode.REFRESH_INVALID
    assert "X-Impersonated-By" not in response.headers
    # The exit request itself is audited; the refused refresh adds nothing.
    assert [row.metadata_ for row in await _audit_rows(db_session)] == [
        row.metadata_ for row in rows_before
    ]


async def test__impersonation_audit__reused_refresh_records_admin_on_security_event_only(
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    builder: ServiceBuilder,
    clock: FrozenClock,
) -> None:
    admin = await create_admin(db_session, hasher)
    target = await create_user(db_session, hasher, email="player@example.com")
    admin_id, target_id = admin.id, target.id
    started = await builder.impersonation().start(
        admin_id=admin_id, target_id=target_id, reason="support ticket", ctx=make_ctx()
    )
    body = {"refresh_token": started.tokens.refresh_token}
    await client.post(_REFRESH, json=body)
    clock.advance(timedelta(seconds=30))  # past the grace window: a consumed token is reuse

    response = await client.post(_REFRESH, json=body)

    reuse_rows = await audit_rows(db_session, "refresh.reuse_detected")
    assert response.status_code == HTTPStatus.UNAUTHORIZED
    assert response.json()["error_code"] == ErrorCode.REFRESH_REUSE_DETECTED
    assert "X-Impersonated-By" not in response.headers
    assert [(row.actor_user_id, row.act_user_id) for row in reuse_rows] == [(target_id, admin_id)]
    assert len(await _audit_rows(db_session)) == 1  # only the successful refresh


async def test__impersonation_audit__rotated_token_refresh_is_audited_without_query_string(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, builder: ServiceBuilder
) -> None:
    admin = await create_admin(db_session, hasher)
    target = await create_user(db_session, hasher, email="player@example.com")
    admin_id = admin.id
    started = await builder.impersonation().start(
        admin_id=admin_id, target_id=target.id, reason="support ticket", ctx=make_ctx()
    )
    first = await client.post(_REFRESH, json={"refresh_token": started.tokens.refresh_token})

    second = await client.post(
        f"{_REFRESH}?email=player@example.com",
        json={"refresh_token": first.json()["refresh_token"]},
    )

    assert second.status_code == HTTPStatus.OK
    assert second.headers["X-Impersonated-By"] == str(admin_id)
    assert [(row.act_user_id, row.metadata_) for row in await _audit_rows(db_session)] == [
        (admin_id, {"method": "POST", "path": _REFRESH}),
        (admin_id, {"method": "POST", "path": _REFRESH}),
    ]


async def test__impersonation_audit__refresh_after_session_expiry_is_not_audited(
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    builder: ServiceBuilder,
    clock: FrozenClock,
) -> None:
    admin = await create_admin(db_session, hasher)
    target = await create_user(db_session, hasher, email="player@example.com")
    started = await builder.impersonation().start(
        admin_id=admin.id, target_id=target.id, reason="support ticket", ctx=make_ctx()
    )
    clock.advance(timedelta(days=1))

    response = await client.post(_REFRESH, json={"refresh_token": started.tokens.refresh_token})

    assert response.status_code == HTTPStatus.UNAUTHORIZED
    assert response.json()["error_code"] == ErrorCode.REFRESH_INVALID
    assert "X-Impersonated-By" not in response.headers
    assert await _audit_rows(db_session) == []


async def test__impersonation_audit__refresh_refused_for_inactive_target_is_not_audited(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, builder: ServiceBuilder
) -> None:
    admin = await create_admin(db_session, hasher)
    target = await create_user(db_session, hasher, email="player@example.com")
    target_id = target.id
    started = await builder.impersonation().start(
        admin_id=admin.id, target_id=target_id, reason="support ticket", ctx=make_ctx()
    )
    # Status only: the session and the token family stay open, so the refresh guard must refuse.
    await db_session.execute(
        update(User).where(User.id == target_id).values(status=UserStatus.INACTIVE)
    )
    await db_session.commit()

    response = await client.post(_REFRESH, json={"refresh_token": started.tokens.refresh_token})

    assert response.status_code == HTTPStatus.UNAUTHORIZED
    assert response.json()["error_code"] == ErrorCode.REFRESH_INVALID
    assert "X-Impersonated-By" not in response.headers
    assert await _audit_rows(db_session) == []


async def test__impersonation_audit__refresh_with_act_access_token_writes_one_row_per_credential(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, builder: ServiceBuilder
) -> None:
    admin = await create_admin(db_session, hasher)
    target = await create_user(db_session, hasher, email="player@example.com")
    admin_id = admin.id
    started = await builder.impersonation().start(
        admin_id=admin_id, target_id=target.id, reason="support ticket", ctx=make_ctx()
    )

    response = await client.post(
        _REFRESH,
        json={"refresh_token": started.tokens.refresh_token},
        headers=bearer(started.tokens.access_token),
    )

    assert response.status_code == HTTPStatus.OK
    assert response.headers.get_list("X-Impersonated-By") == [str(admin_id)]
    assert [(row.act_user_id, row.metadata_) for row in await _audit_rows(db_session)] == [
        (admin_id, {"method": "POST", "path": _REFRESH}),
        (admin_id, {"method": "POST", "path": _REFRESH}),
    ]


@mark.parametrize("authorization", ["Basic {token}", "Bearer", "{token}"])
async def test__impersonation_audit__header_rejected_by_auth_is_not_audited(
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    builder: ServiceBuilder,
    authorization: str,
) -> None:
    admin = await create_admin(db_session, hasher)
    target = await create_user(db_session, hasher, email="player@example.com")
    started = await builder.impersonation().start(
        admin_id=admin.id, target_id=target.id, reason="support ticket", ctx=make_ctx()
    )
    header = authorization.format(token=started.tokens.access_token)

    response = await client.get(_ME, headers={"Authorization": header})

    assert response.status_code == HTTPStatus.UNAUTHORIZED
    assert "X-Impersonated-By" not in response.headers
    assert await _audit_rows(db_session) == []
