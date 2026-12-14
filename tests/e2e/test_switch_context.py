from http import HTTPStatus

from httpx import AsyncClient
from pytest import mark
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.security import AccessTokenCodec, PasswordHasher
from src.models.audit import AuditLog
from src.models.enums import LinkStatus, Role
from src.models.identity import User
from tests.e2e.conftest import bearer, login
from tests.fakes.clock import FrozenClock
from tests.helpers import (
    at,
    create_coach,
    create_player_profile,
    create_trainer,
    create_user,
    link_player,
)

pytestmark = mark.integration

_SWITCH = "/api/v1/auth/switch-context"
_REFRESH = "/api/v1/auth/refresh"


async def _player_with_two_trainers(
    session: AsyncSession, hasher: PasswordHasher, clock: FrozenClock
) -> tuple[User, User]:
    first = await create_trainer(session, hasher, email="t1@example.com", slug="t1")
    second = await create_trainer(session, hasher, email="t2@example.com", slug="t2")
    player = await create_user(session, hasher, email="p@example.com")
    own = await create_player_profile(session, player)
    await link_player(session, first, own, linked_at=at(clock.now(), days=-2))
    await link_player(session, second, own, linked_at=at(clock.now(), days=-1))
    return first, second


async def test__switch_context__login_defaults_to_latest_trainer_and_switch_rotates_pair(
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    clock: FrozenClock,
    codec: AccessTokenCodec,
) -> None:
    first, second = await _player_with_two_trainers(db_session, hasher, clock)
    tokens = await login(client, "p@example.com")

    response = await client.post(
        _SWITCH,
        json={"trainer_id": str(first.id), "refresh_token": tokens["refresh_token"]},
        headers=bearer(tokens["access_token"]),
    )

    body = response.json()
    assert tokens["trainer_id"] == str(second.id)
    assert response.status_code == HTTPStatus.OK
    assert body["trainer_id"] == str(first.id)
    assert codec.decode(body["access_token"]).trainer_id == first.id
    assert body["refresh_token"] != tokens["refresh_token"]
    refreshed = await client.post(_REFRESH, json={"refresh_token": body["refresh_token"]})
    assert refreshed.json()["trainer_id"] == str(first.id)


async def test__switch_context__retry_within_grace_returns_same_successor_for_new_tenant(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, clock: FrozenClock
) -> None:
    first, _ = await _player_with_two_trainers(db_session, hasher, clock)
    tokens = await login(client, "p@example.com")
    payload = {"trainer_id": str(first.id), "refresh_token": tokens["refresh_token"]}

    original = await client.post(_SWITCH, json=payload, headers=bearer(tokens["access_token"]))
    retry = await client.post(_SWITCH, json=payload, headers=bearer(tokens["access_token"]))

    assert retry.status_code == HTTPStatus.OK
    assert retry.json()["refresh_token"] == original.json()["refresh_token"]
    assert retry.json()["trainer_id"] == str(first.id)


async def test__switch_context__replay_for_a_different_trainer_is_refused(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, clock: FrozenClock
) -> None:
    first, second = await _player_with_two_trainers(db_session, hasher, clock)
    tokens = await login(client, "p@example.com")
    headers = bearer(tokens["access_token"])
    await client.post(
        _SWITCH,
        json={"trainer_id": str(first.id), "refresh_token": tokens["refresh_token"]},
        headers=headers,
    )

    other = await client.post(
        _SWITCH,
        json={"trainer_id": str(second.id), "refresh_token": tokens["refresh_token"]},
        headers=headers,
    )

    assert other.status_code == HTTPStatus.UNAUTHORIZED
    assert other.json()["error_code"] == "REFRESH_INVALID"


async def test__switch_context__unlinked_or_inactive_link_is_context_not_linked(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, clock: FrozenClock
) -> None:
    stranger = await create_trainer(db_session, hasher, email="s@example.com", slug="s")
    gone = await create_trainer(db_session, hasher, email="g@example.com", slug="g")
    player = await create_user(db_session, hasher, email="p@example.com")
    own = await create_player_profile(db_session, player)
    await link_player(db_session, gone, own, status=LinkStatus.INACTIVE, linked_at=clock.now())
    tokens = await login(client, "p@example.com")

    for trainer in (stranger, gone):
        response = await client.post(
            _SWITCH,
            json={"trainer_id": str(trainer.id), "refresh_token": tokens["refresh_token"]},
            headers=bearer(tokens["access_token"]),
        )
        assert response.status_code == HTTPStatus.NOT_FOUND
        assert response.json()["error_code"] == "CONTEXT_NOT_LINKED"


async def test__switch_context__refresh_token_of_another_session_is_401(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, clock: FrozenClock
) -> None:
    first, _ = await _player_with_two_trainers(db_session, hasher, clock)
    mine = await login(client, "p@example.com")
    other_session = await login(client, "p@example.com")

    response = await client.post(
        _SWITCH,
        json={"trainer_id": str(first.id), "refresh_token": other_session["refresh_token"]},
        headers=bearer(mine["access_token"]),
    )

    assert response.status_code == HTTPStatus.UNAUTHORIZED


async def test__switch_context__only_players_and_coaches_may_switch(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    trainer = await create_trainer(db_session, hasher)
    tokens = await login(client, trainer.email)

    response = await client.post(
        _SWITCH,
        json={"trainer_id": str(trainer.id), "refresh_token": tokens["refresh_token"]},
        headers=bearer(tokens["access_token"]),
    )

    assert response.status_code == HTTPStatus.FORBIDDEN


async def test__switch_context__coach_can_switch_to_own_trainer(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    trainer = await create_trainer(db_session, hasher)
    coach, _ = await create_coach(db_session, hasher, trainer)
    tokens = await login(client, coach.email)

    response = await client.post(
        _SWITCH,
        json={"trainer_id": str(trainer.id), "refresh_token": tokens["refresh_token"]},
        headers=bearer(tokens["access_token"]),
    )

    assert response.status_code == HTTPStatus.OK
    assert coach.role is Role.COACH


async def test__switch_context__audits_once_even_when_retried_within_grace(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, clock: FrozenClock
) -> None:
    first, second = await _player_with_two_trainers(db_session, hasher, clock)
    tokens = await login(client, "p@example.com")
    payload = {"trainer_id": str(first.id), "refresh_token": tokens["refresh_token"]}

    first_response = await client.post(
        _SWITCH, json=payload, headers=bearer(tokens["access_token"])
    )
    retry_response = await client.post(
        _SWITCH, json=payload, headers=bearer(tokens["access_token"])
    )

    assert first_response.status_code == HTTPStatus.OK
    assert retry_response.status_code == HTTPStatus.OK
    assert retry_response.json()["refresh_token"] == first_response.json()["refresh_token"]
    rows = (
        await db_session.scalars(select(AuditLog).where(AuditLog.action == "auth.context_switched"))
    ).all()
    assert [row.metadata_ for row in rows] == [{"from": str(second.id), "to": str(first.id)}]


async def test__switch_context__does_not_audit_switch_to_current_tenant(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, clock: FrozenClock
) -> None:
    _, current = await _player_with_two_trainers(db_session, hasher, clock)
    tokens = await login(client, "p@example.com")
    payload = {"trainer_id": str(current.id), "refresh_token": tokens["refresh_token"]}

    response = await client.post(_SWITCH, json=payload, headers=bearer(tokens["access_token"]))

    rows = (
        await db_session.scalars(select(AuditLog).where(AuditLog.action == "auth.context_switched"))
    ).all()
    assert response.status_code == HTTPStatus.OK
    assert rows == []
