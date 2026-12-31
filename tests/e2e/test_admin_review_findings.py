"""Regression tests for TASK-003 review findings M2, M5 and M6.

M5: a child login is erased with the profile it signs in to.
"""

from datetime import date
from http import HTTPStatus
from socket import socket
from uuid import uuid4

from httpx import AsyncClient
from pytest import mark
from pytest_mock import MockerFixture
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.state import AppState
from src.core.errors import ErrorCode
from src.core.security import AccessTokenCodec, PasswordHasher
from src.db.session import create_engine, create_session_factory
from src.models.enums import Role, UserStatus
from src.models.identity import User
from src.models.profiles import PlayerProfile
from tests.e2e.conftest import bearer, login
from tests.helpers import (
    create_admin,
    create_player_profile,
    create_user,
    read,
    text_columns_containing,
)

pytestmark = mark.integration

_USERS = "/api/v1/admin/users"
# Distinctive values, so that a column scan cannot match unrelated rows.
_TRAINER = {
    "email": "zebulon.quistgaard@example.com",
    "first_name": "Zebulon",
    "last_name": "Quistgaard",
    "business_name": "Quistgaard Academy",
    "slug": "zebulon-quistgaard",
    "timezone": "UTC",
}
_CHILD_NAME = "Ottoline Vexley"
_CHILD_SCHOOL = "Vexley Primary"
_CHILD_BIRTH_DATE = date(2016, 3, 4)


async def test__erase_provisioned_trainer__leaves_no_personal_text_in_any_column(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    headers = await _admin_headers(client, db_session, hasher)
    provisioned = await client.post(f"{_USERS}/trainers", json=_TRAINER, headers=headers)
    assert provisioned.status_code == HTTPStatus.CREATED, provisioned.text

    erased = await client.delete(f"{_USERS}/{provisioned.json()['id']}", headers=headers)

    assert erased.status_code == HTTPStatus.OK, erased.text
    residue = {
        needle: columns
        for needle in ("zebulon", "quistgaard")  # names, email, slug and business name
        if (columns := await text_columns_containing(db_session, needle))
    }
    assert residue == {}


async def test__erase_child_login__anonymises_the_login_and_its_profile(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    headers = await _admin_headers(client, db_session, hasher)
    parent = await create_user(db_session, hasher, email="parent@example.com")
    child = await create_user(db_session, hasher, email="child@example.com")
    profile = await create_player_profile(
        db_session,
        parent,
        display_name=_CHILD_NAME,
        is_dependent=True,
        login_user=child,
        birth_date=_CHILD_BIRTH_DATE,
    )
    profile_id, parent_id, child_id = profile.id, parent.id, child.id
    async with db_session.begin():
        profile.school = _CHILD_SCHOOL
        profile.emergency_contact = {"name": _CHILD_NAME}

    response = await client.delete(f"{_USERS}/{child_id}", headers=headers)

    async def stored(session: AsyncSession) -> tuple[PlayerProfile, UserStatus, UserStatus]:
        statement = select(PlayerProfile).where(PlayerProfile.id == profile_id)
        row = (
            await session.execute(statement.execution_options(populate_existing=True))
        ).scalar_one()
        statuses = select(User.status).where(User.id == child_id)
        parent_statuses = select(User.status).where(User.id == parent_id)
        return (
            row,
            (await session.execute(statuses)).scalar_one(),
            (await session.execute(parent_statuses)).scalar_one(),
        )

    row, child_status, parent_status = await read(db_session, stored)

    assert response.status_code == HTTPStatus.OK, response.text
    assert response.json()["erased_dependent_count"] == 0
    assert (row.display_name, row.birth_date, row.school, row.emergency_contact, row.is_active) == (
        "Deleted Player",
        None,
        None,
        None,
        False,
    )
    assert (child_status, parent_status) == (UserStatus.DELETED, UserStatus.ACTIVE)
    residue = {
        needle: columns
        for needle in ("ottoline", "vexley", "child@example.com")
        if (columns := await text_columns_containing(db_session, needle))
    }
    assert residue == {}


async def test__impersonation_audit__unreachable_database_is_503_audit_unavailable(
    client: AsyncClient, app_state: AppState, codec: AccessTokenCodec
) -> None:
    with socket() as probe:
        probe.bind(("127.0.0.1", 0))
        closed_port = probe.getsockname()[1]
    engine = create_engine(f"postgresql+asyncpg://unused:unused@127.0.0.1:{closed_port}/unused")
    app_state.session_factory = create_session_factory(engine)

    try:
        response = await client.get("/api/v1/me", headers=_impersonated(codec))
    finally:
        await engine.dispose()

    assert response.status_code == HTTPStatus.SERVICE_UNAVAILABLE
    assert response.json()["error_code"] == ErrorCode.AUDIT_UNAVAILABLE


async def test__impersonation_audit__database_timeout_is_503_audit_unavailable(
    client: AsyncClient, app_state: AppState, codec: AccessTokenCodec, mocker: MockerFixture
) -> None:
    app_state.session_factory = mocker.Mock(side_effect=TimeoutError("connect timed out"))

    response = await client.get("/api/v1/me", headers=_impersonated(codec))

    assert response.status_code == HTTPStatus.SERVICE_UNAVAILABLE
    assert response.json()["error_code"] == ErrorCode.AUDIT_UNAVAILABLE


async def _admin_headers(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> dict[str, str]:
    await create_admin(db_session, hasher)
    return bearer((await login(client, "admin@example.com"))["access_token"])


def _impersonated(codec: AccessTokenCodec) -> dict[str, str]:
    token = codec.issue(
        user_id=uuid4(), role=Role.PLAYER, trainer_id=None, family_id=uuid4(), act=uuid4()
    )
    return bearer(token)
