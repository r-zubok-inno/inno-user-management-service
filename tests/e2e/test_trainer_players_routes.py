from http import HTTPStatus
from uuid import uuid4

from httpx import AsyncClient
from pytest import mark
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.errors import ErrorCode
from src.core.security import AccessTokenCodec, PasswordHasher
from src.models.audit import AuditLog
from src.models.enums import LinkStatus, Role
from src.models.profiles import TrainerPlayerLink
from tests.e2e.conftest import bearer, login
from tests.fakes.clock import FrozenClock
from tests.fakes.rsvp import FakeRsvpGateway
from tests.helpers import create_player_profile, create_trainer, create_user, link_player, read

pytestmark = mark.integration

_URL = "/api/v1/trainer/players/{player_id}"


async def test__end_player_link__204_then_link_inactive_and_audit_written(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, clock: FrozenClock
) -> None:
    trainer = await create_trainer(db_session, hasher)
    parent = await create_user(db_session, hasher, email="parent@example.com")
    kid = await create_player_profile(db_session, parent, is_dependent=True)
    await link_player(db_session, trainer, kid, linked_at=clock.now())
    tokens = await login(client, "trainer@example.com")

    response = await client.delete(
        _URL.format(player_id=kid.id), headers=bearer(tokens["access_token"])
    )

    async def state(session: AsyncSession) -> tuple[list[LinkStatus], list[str]]:
        statuses = list((await session.execute(select(TrainerPlayerLink.status))).scalars())
        actions = list((await session.execute(select(AuditLog.action))).scalars())
        return statuses, actions

    assert response.status_code == HTTPStatus.NO_CONTENT
    assert response.content == b""
    statuses, actions = await read(db_session, state)
    assert statuses == [LinkStatus.INACTIVE]
    assert "trainer_link.ended" in actions


async def test__end_player_link__second_call_is_204(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, clock: FrozenClock
) -> None:
    trainer = await create_trainer(db_session, hasher)
    parent = await create_user(db_session, hasher, email="parent@example.com")
    kid = await create_player_profile(db_session, parent, is_dependent=True)
    await link_player(db_session, trainer, kid, linked_at=clock.now())
    headers = bearer((await login(client, "trainer@example.com"))["access_token"])

    first = await client.delete(_URL.format(player_id=kid.id), headers=headers)
    second = await client.delete(_URL.format(player_id=kid.id), headers=headers)

    assert (first.status_code, second.status_code) == (HTTPStatus.NO_CONTENT, HTTPStatus.NO_CONTENT)


async def test__end_player_link__foreign_tenant_profile_is_404_envelope(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, clock: FrozenClock
) -> None:
    await create_trainer(db_session, hasher)
    other = await create_trainer(db_session, hasher, email="t2@example.com", slug="other")
    parent = await create_user(db_session, hasher, email="parent@example.com")
    kid = await create_player_profile(db_session, parent, is_dependent=True)
    await link_player(db_session, other, kid, linked_at=clock.now())
    tokens = await login(client, "trainer@example.com")

    response = await client.delete(
        _URL.format(player_id=kid.id), headers=bearer(tokens["access_token"])
    )

    assert response.status_code == HTTPStatus.NOT_FOUND
    assert response.json()["error_code"] == ErrorCode.NOT_FOUND


async def test__end_player_link__active_commitment_is_409(
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    clock: FrozenClock,
    rsvp: FakeRsvpGateway,
) -> None:
    trainer = await create_trainer(db_session, hasher)
    parent = await create_user(db_session, hasher, email="parent@example.com")
    kid = await create_player_profile(db_session, parent, is_dependent=True)
    await link_player(db_session, trainer, kid, linked_at=clock.now())
    rsvp.blocked.add((kid.id, trainer.id))
    tokens = await login(client, "trainer@example.com")

    response = await client.delete(
        _URL.format(player_id=kid.id), headers=bearer(tokens["access_token"])
    )

    assert response.status_code == HTTPStatus.CONFLICT
    assert response.json()["error_code"] == ErrorCode.ACTIVE_COMMITMENTS


@mark.parametrize(
    ("email", "role"),
    [("parent@example.com", Role.PLAYER), ("coach@example.com", Role.COACH)],
)
async def test__end_player_link__non_trainer_role_is_403(
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    clock: FrozenClock,
    email: str,
    role: Role,
) -> None:
    await create_user(db_session, hasher, email=email, role=role)
    tokens = await login(client, email)

    response = await client.delete(
        _URL.format(player_id="00000000-0000-7000-8000-000000000000"),
        headers=bearer(tokens["access_token"]),
    )

    assert response.status_code == HTTPStatus.FORBIDDEN
    assert response.json()["error_code"] == ErrorCode.FORBIDDEN


async def test__end_player_link__without_token_is_401(client: AsyncClient) -> None:
    response = await client.delete(_URL.format(player_id="00000000-0000-7000-8000-000000000000"))

    assert response.status_code == HTTPStatus.UNAUTHORIZED


async def test__end_player_link__trainer_token_without_context_is_404_context_not_linked(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, codec: AccessTokenCodec
) -> None:
    trainer = await create_trainer(db_session, hasher)
    token = codec.issue(user_id=trainer.id, role=Role.TRAINER, trainer_id=None, family_id=uuid4())

    response = await client.delete(
        _URL.format(player_id="00000000-0000-7000-8000-000000000000"), headers=bearer(token)
    )

    assert response.status_code == HTTPStatus.NOT_FOUND
    assert response.json()["error_code"] == ErrorCode.CONTEXT_NOT_LINKED
