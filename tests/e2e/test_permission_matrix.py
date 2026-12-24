"""RBAC of the P2 endpoints, one row per endpoint and one column per caller.

Anonymous is always 401 and a wrong role 403. Ids do not exist and most bodies are empty, so an
allowed caller gets 404 or 422 wherever the endpoint allows it. Public and token-confirm
endpoints have no role and are not listed.
"""

from dataclasses import dataclass
from enum import StrEnum
from http import HTTPMethod, HTTPStatus
from uuid import UUID

from httpx import AsyncClient
from pytest import mark
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.security import PasswordHasher
from tests.conftest import STRONG_PASSWORD
from tests.e2e.conftest import bearer, login
from tests.fakes.clock import FrozenClock
from tests.helpers import (
    create_admin,
    create_coach,
    create_player_profile,
    create_trainer,
    create_user,
    link_player,
)

pytestmark = mark.integration


class Caller(StrEnum):
    TRAINER = "trainer"
    COACH = "coach"
    PLAYER = "player"
    CHILD = "child"
    SUPER_ADMIN = "super_admin"
    ANONYMOUS = "anonymous"


@dataclass(frozen=True)
class Row:
    method: HTTPMethod
    path: str
    trainer: int
    coach: int
    player: int
    child: int
    super_admin: int
    body: dict[str, object] | None = None


_MISSING = UUID("00000000-0000-7000-8000-000000000000")
_OK = HTTPStatus.OK
_ACCEPTED = HTTPStatus.ACCEPTED
_NO = HTTPStatus.FORBIDDEN
_GONE = HTTPStatus.NOT_FOUND
_BAD = HTTPStatus.UNPROCESSABLE_ENTITY

_PLAYER = f"/me/players/{_MISSING}"
_DEPENDENT: dict[str, object] = {
    "display_name": "Sam Doe",
    "birth_date": "2018-05-01",
    "gender": "female",
    "trainer_ids": [str(_MISSING)],
}
_LOGIN: dict[str, object] = {"username": "sam.doe", "password": STRONG_PASSWORD}
_EMAIL: dict[str, object] = {
    "new_email": "new@example.com",
    "current_password": STRONG_PASSWORD,
}

# Columns: method, path, trainer, coach, player, child, super_admin, body
_MATRIX = [
    Row(HTTPMethod.POST, "/trainer/share-links", _BAD, _NO, _NO, _NO, _NO, {}),
    Row(HTTPMethod.GET, "/trainer/share-links", _OK, _NO, _NO, _NO, _NO),
    Row(HTTPMethod.DELETE, f"/trainer/share-links/{_MISSING}", _GONE, _NO, _NO, _NO, _NO),
    Row(HTTPMethod.GET, "/trainer/coaches", _OK, _NO, _NO, _NO, _NO),
    Row(HTTPMethod.POST, f"/trainer/coaches/{_MISSING}/deactivate", _GONE, _NO, _NO, _NO, _NO),
    Row(HTTPMethod.GET, f"/trainer/coaches/{_MISSING}/availability", _GONE, _NO, _NO, _NO, _NO),
    Row(HTTPMethod.DELETE, f"/trainer/players/{_MISSING}", _GONE, _NO, _NO, _NO, _NO),
    Row(HTTPMethod.GET, f"/trainer/players/{_MISSING}/availability", _GONE, _NO, _NO, _NO, _NO),
    Row(HTTPMethod.GET, "/me/coach-profile", _NO, _OK, _NO, _NO, _NO),
    Row(HTTPMethod.PATCH, "/me/coach-profile", _NO, _BAD, _NO, _NO, _NO, {"is_public": None}),
    Row(HTTPMethod.GET, "/me/contexts", _NO, _OK, _OK, _OK, _NO),
    Row(HTTPMethod.POST, "/auth/switch-context", _NO, _BAD, _BAD, _BAD, _NO, {}),
    Row(HTTPMethod.GET, "/me/players", _NO, _NO, _OK, _OK, _NO),
    Row(HTTPMethod.POST, "/me/players", _NO, _NO, _GONE, _NO, _NO, _DEPENDENT),
    Row(HTTPMethod.GET, _PLAYER, _NO, _NO, _GONE, _GONE, _NO),
    Row(HTTPMethod.PATCH, _PLAYER, _NO, _NO, _GONE, _GONE, _NO, {}),
    Row(HTTPMethod.DELETE, _PLAYER, _NO, _NO, _GONE, _NO, _NO),
    Row(
        HTTPMethod.POST,
        f"{_PLAYER}/trainers",
        _NO,
        _NO,
        _GONE,
        _NO,
        _NO,
        {"trainer_id": str(_MISSING)},
    ),
    Row(HTTPMethod.DELETE, f"{_PLAYER}/trainers/{_MISSING}", _NO, _NO, _GONE, _NO, _NO),
    Row(HTTPMethod.POST, f"{_PLAYER}/login", _NO, _NO, _GONE, _NO, _NO, _LOGIN),
    Row(HTTPMethod.GET, "/me/availability", _NO, _OK, _OK, _OK, _NO),
    Row(HTTPMethod.PUT, "/me/availability", _NO, _BAD, _BAD, _BAD, _NO, {}),
    Row(HTTPMethod.GET, f"{_PLAYER}/availability", _NO, _NO, _GONE, _GONE, _NO),
    Row(HTTPMethod.PUT, f"{_PLAYER}/availability", _NO, _NO, _GONE, _GONE, _NO, {"windows": []}),
    Row(
        HTTPMethod.POST, "/me/email-change", _ACCEPTED, _ACCEPTED, _ACCEPTED, _NO, _ACCEPTED, _EMAIL
    ),
    Row(HTTPMethod.POST, "/me/avatar/upload-url", _BAD, _BAD, _BAD, _BAD, _BAD, {}),
    Row(HTTPMethod.POST, "/me/avatar/confirm", _BAD, _BAD, _BAD, _BAD, _BAD, {}),
]


@mark.parametrize("caller", list(Caller))
@mark.parametrize("row", _MATRIX, ids=lambda row: f"{row.method} {row.path}")
async def test__permission_matrix__status_per_role(
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    clock: FrozenClock,
    row: Row,
    caller: Caller,
) -> None:
    headers = await _sign_in(client, db_session, hasher, clock, caller)
    expected = HTTPStatus.UNAUTHORIZED if caller is Caller.ANONYMOUS else getattr(row, caller)

    response = await client.request(
        row.method, f"/api/v1{row.path}", headers=headers, json=row.body
    )

    assert response.status_code == expected, response.text


async def _sign_in(
    client: AsyncClient,
    session: AsyncSession,
    hasher: PasswordHasher,
    clock: FrozenClock,
    caller: Caller,
) -> dict[str, str]:
    """A fully set up account of the caller's kind, so a refusal can only come from RBAC."""
    if caller is Caller.ANONYMOUS:
        return {}
    trainer = await create_trainer(session, hasher)
    email = trainer.email
    if caller is Caller.SUPER_ADMIN:
        email = (await create_admin(session, hasher)).email
    elif caller is Caller.COACH:
        email = (await create_coach(session, hasher, trainer))[0].email
    elif caller in (Caller.PLAYER, Caller.CHILD):
        parent = await create_user(session, hasher, email="player@example.com")
        child = None
        if caller is Caller.CHILD:
            child = await create_user(session, hasher, email="child@example.com")
        profile = await create_player_profile(
            session, parent, is_dependent=child is not None, login_user=child
        )
        await link_player(session, trainer, profile, linked_at=clock.now())
        email = (child or parent).email
    return bearer((await login(client, email))["access_token"])
