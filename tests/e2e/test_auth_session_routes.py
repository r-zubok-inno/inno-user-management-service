from dataclasses import replace
from datetime import timedelta
from http import HTTPStatus

from httpx import ASGITransport, AsyncClient
from pytest import mark
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.deps import RequestContextDep
from src.api.state import AppState
from src.core.security import PasswordHasher
from src.main import create_app
from src.models.audit import AuditLog
from src.models.enums import LinkStatus, UserStatus
from src.models.identity import User
from src.models.profiles import TrainerPlayerLink
from tests.conftest import STRONG_PASSWORD
from tests.e2e.conftest import bearer
from tests.fakes.clock import FrozenClock
from tests.helpers import (
    create_player_profile,
    create_trainer,
    create_user,
    link_player,
    read,
)

pytestmark = mark.integration

_LOGIN = "/api/v1/auth/login"
_REFRESH = "/api/v1/auth/refresh"
_LOGOUT = "/api/v1/auth/logout"


async def test__login__returns_auth_response(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    user = await create_user(db_session, hasher, email="player@example.com")

    response = await client.post(
        _LOGIN, json={"identifier": "player@example.com", "password": STRONG_PASSWORD}
    )

    body = response.json()
    assert response.status_code == HTTPStatus.OK
    assert (
        body["token_type"] == "bearer" and body["expires_in"] == 900 and body["trainer_id"] is None
    )
    assert body["user"] == {
        "id": str(user.id),
        "email": "player@example.com",
        "role": "player",
        "status": "active",
        "email_verified": False,
        "must_change_password": False,
    }
    assert set(body) == {
        "access_token",
        "refresh_token",
        "token_type",
        "expires_in",
        "trainer_id",
        "user",
    }


async def test__login__failures_are_indistinguishable(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    await create_user(db_session, hasher, email="a@example.com")
    await create_user(db_session, hasher, email="b@example.com", status=UserStatus.INACTIVE)

    bodies = []
    for identifier in ("a@example.com", "b@example.com", "ghost@example.com"):
        password = "wrong-password-123" if identifier == "a@example.com" else STRONG_PASSWORD
        response = await client.post(_LOGIN, json={"identifier": identifier, "password": password})
        assert response.status_code == HTTPStatus.UNAUTHORIZED
        bodies.append({key: value for key, value in response.json().items() if key != "request_id"})

    assert bodies[0] == bodies[1] == bodies[2]
    assert bodies[0]["error_code"] == "INVALID_CREDENTIALS"


async def test__login__rejects_unknown_fields(client: AsyncClient) -> None:
    response = await client.post(
        _LOGIN, json={"identifier": "a", "password": "b", "role": "super_admin"}
    )

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert response.json()["error_code"] == "VALIDATION_ERROR"


async def test__login__is_limited_to_five_per_minute_per_identifier(client: AsyncClient) -> None:
    statuses = [
        (
            await client.post(_LOGIN, json={"identifier": "x@example.com", "password": "pw"})
        ).status_code
        for _ in range(6)
    ]

    assert statuses == [HTTPStatus.UNAUTHORIZED] * 5 + [HTTPStatus.TOO_MANY_REQUESTS]


async def test__login__ip_limit_blocks_the_eleventh_attempt(client: AsyncClient) -> None:
    statuses = [
        (
            await client.post(
                _LOGIN, json={"identifier": f"user{index}@example.com", "password": "pw"}
            )
        ).status_code
        for index in range(11)
    ]

    assert statuses[:10] == [HTTPStatus.UNAUTHORIZED] * 10
    assert statuses[10] == HTTPStatus.TOO_MANY_REQUESTS


async def test__refresh__rotates_replays_in_grace_and_detects_reuse(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, clock: FrozenClock
) -> None:
    await create_user(db_session, hasher, email="player@example.com")
    login = (
        await client.post(
            _LOGIN, json={"identifier": "player@example.com", "password": STRONG_PASSWORD}
        )
    ).json()

    first = await client.post(_REFRESH, json={"refresh_token": login["refresh_token"]})
    retry = await client.post(_REFRESH, json={"refresh_token": login["refresh_token"]})
    clock.advance(timedelta(seconds=6))
    reuse = await client.post(_REFRESH, json={"refresh_token": login["refresh_token"]})
    successor = await client.post(_REFRESH, json={"refresh_token": first.json()["refresh_token"]})

    assert first.status_code == retry.status_code == HTTPStatus.OK
    assert retry.json()["refresh_token"] == first.json()["refresh_token"]
    assert (reuse.status_code, reuse.json()["error_code"]) == (
        HTTPStatus.UNAUTHORIZED,
        "REFRESH_REUSE_DETECTED",
    )
    assert successor.json()["error_code"] == "REFRESH_INVALID"
    assert set(first.json()) == {
        "access_token",
        "refresh_token",
        "token_type",
        "expires_in",
        "trainer_id",
    }


async def test__logout__returns_204_and_revokes_the_family(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    await create_user(db_session, hasher, email="player@example.com")
    login = (
        await client.post(
            _LOGIN, json={"identifier": "player@example.com", "password": STRONG_PASSWORD}
        )
    ).json()

    logout = await client.post(
        _LOGOUT,
        json={"refresh_token": login["refresh_token"]},
        headers=bearer(login["access_token"]),
    )
    refresh = await client.post(_REFRESH, json={"refresh_token": login["refresh_token"]})
    unknown = await client.post(
        _LOGOUT, json={"refresh_token": "u" * 43}, headers=bearer(login["access_token"])
    )

    assert (logout.status_code, unknown.status_code) == (
        HTTPStatus.NO_CONTENT,
        HTTPStatus.NO_CONTENT,
    )
    assert refresh.json()["error_code"] == "REFRESH_INVALID"


async def test__logout__is_allowed_under_forced_password_change(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    await create_user(db_session, hasher, email="t@example.com", must_change_password=True)
    login = (
        await client.post(_LOGIN, json={"identifier": "t@example.com", "password": STRONG_PASSWORD})
    ).json()

    response = await client.post(
        _LOGOUT,
        json={"refresh_token": login["refresh_token"]},
        headers=bearer(login["access_token"]),
    )

    assert response.status_code == HTTPStatus.NO_CONTENT


async def test__openapi__lists_p1_auth_paths(client: AsyncClient) -> None:
    schema = (await client.get("/api/v1/openapi.json")).json()

    assert {"/api/v1/auth/login", "/api/v1/auth/refresh", "/api/v1/auth/logout"} <= set(
        schema["paths"]
    )


async def test__login_and_logout__are_audited_by_user_id_only(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    user = await create_user(db_session, hasher, email="player@example.com")
    await client.post(_LOGIN, json={"identifier": "player@example.com", "password": "wrong-pass-1"})
    await client.post(_LOGIN, json={"identifier": "nobody@example.com", "password": "wrong-pass-1"})
    login = (
        await client.post(
            _LOGIN, json={"identifier": "player@example.com", "password": STRONG_PASSWORD}
        )
    ).json()
    await client.post(
        _LOGOUT,
        json={"refresh_token": login["refresh_token"]},
        headers=bearer(login["access_token"]),
    )

    rows = await read(db_session, lambda s: s.scalars(select(AuditLog).order_by(AuditLog.id)))

    entries = [(row.action, row.actor_user_id, row.metadata_) for row in rows]
    assert entries == [
        ("auth.login_failed", user.id, {"reason": "bad_password"}),
        ("auth.login_failed", None, {"reason": "unknown_account"}),
        ("auth.login_succeeded", user.id, None),
        ("auth.logout", user.id, None),
    ]


async def test__client_ip__comes_from_forwarded_header_only_for_trusted_proxy(
    app_state: AppState,
) -> None:
    expected_trusted, expected_untrusted = "198.51.100.9", "127.0.0.1"
    results = []
    for allowed in ("127.0.0.1", "10.9.9.9"):
        state = replace(
            app_state,
            settings=app_state.settings.model_copy(update={"forwarded_allow_ips": allowed}),
        )
        app = create_app(state)

        @app.get("/probe/ip")
        async def probe(ctx: RequestContextDep) -> dict[str, str]:
            return {"ip": ctx.ip}

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
            response = await http.get("/probe/ip", headers={"X-Forwarded-For": expected_trusted})
        results.append(response.json()["ip"])

    assert results == [expected_trusted, expected_untrusted]


async def test__refresh__refused_for_an_inactive_user_without_consuming_the_token(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, clock: FrozenClock
) -> None:
    user = await create_user(db_session, hasher, email="player@example.com")
    user_id = user.id  # later commits expire ORM instances
    tokens = (
        await client.post(
            _LOGIN, json={"identifier": "player@example.com", "password": STRONG_PASSWORD}
        )
    ).json()
    body = {"refresh_token": tokens["refresh_token"]}
    set_status = update(User).where(User.id == user_id)

    # A status change alone, without the token revocation that deactivate also performs.
    async with db_session.begin():
        await db_session.execute(set_status.values(status=UserStatus.INACTIVE))
    refused = await client.post(_REFRESH, json=body)
    clock.advance(timedelta(seconds=6))  # past the replay grace window
    async with db_session.begin():
        await db_session.execute(set_status.values(status=UserStatus.ACTIVE))
    accepted = await client.post(_REFRESH, json=body)

    assert (refused.status_code, refused.json()["error_code"]) == (
        HTTPStatus.UNAUTHORIZED,
        "REFRESH_INVALID",
    )
    assert accepted.status_code == HTTPStatus.OK


async def test__refresh__refused_when_the_trainer_link_is_no_longer_active(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, clock: FrozenClock
) -> None:
    trainer = await create_trainer(db_session, hasher)
    trainer_id = trainer.id  # later commits expire ORM instances
    player = await create_user(db_session, hasher, email="player@example.com")
    profile = await create_player_profile(db_session, player)
    await link_player(db_session, trainer, profile, linked_at=clock.now())
    tokens = (
        await client.post(
            _LOGIN, json={"identifier": "player@example.com", "password": STRONG_PASSWORD}
        )
    ).json()
    async with db_session.begin():
        await db_session.execute(update(TrainerPlayerLink).values(status=LinkStatus.INACTIVE))

    response = await client.post(_REFRESH, json={"refresh_token": tokens["refresh_token"]})

    assert tokens["trainer_id"] == str(trainer_id)
    assert (response.status_code, response.json()["error_code"]) == (
        HTTPStatus.UNAUTHORIZED,
        "REFRESH_INVALID",
    )
