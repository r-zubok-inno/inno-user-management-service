"""RBAC of the P2 endpoints, one row per endpoint and one column per caller.

Anonymous is always 401 and a wrong role 403. Ids do not exist and most bodies are empty, so an
allowed caller gets 404 or 422 wherever the endpoint allows it. A 403 is FORBIDDEN, except for a
child on an endpoint open to players, which is CHILD_FORBIDDEN. Every route of the app is either
a row or listed in `_OUTSIDE_MATRIX`.
"""

from dataclasses import dataclass, field
from enum import StrEnum
from http import HTTPMethod, HTTPStatus
from re import escape, fullmatch, split
from uuid import UUID

from httpx import AsyncClient
from pytest import MonkeyPatch, mark
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.config import Settings
from src.core.errors import ErrorCode
from src.core.security import PasswordHasher
from src.main import create_app
from tests.conftest import STRONG_PASSWORD
from tests.e2e.conftest import bearer, login
from tests.fakes.clock import FrozenClock
from tests.helpers import (
    app_routes,
    create_admin,
    create_coach,
    create_player_profile,
    create_share_link,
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
    headers: dict[str, str] = field(default_factory=dict)
    anonymous: int = HTTPStatus.UNAUTHORIZED


_MISSING = UUID("00000000-0000-7000-8000-000000000000")
_OK = HTTPStatus.OK
_ACCEPTED = HTTPStatus.ACCEPTED
_NO = HTTPStatus.FORBIDDEN
_GONE = HTTPStatus.NOT_FOUND
_BAD = HTTPStatus.UNPROCESSABLE_ENTITY

_PLAYER = f"/me/players/{_MISSING}"
_APPROVAL = f"/me/approvals/{_MISSING}"
_KEY = {"Idempotency-Key": "matrix"}
_ADMIN = f"/admin/users/{_MISSING}"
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
    Row(HTTPMethod.GET, "/trainer/branding", _OK, _NO, _NO, _NO, _NO),
    Row(HTTPMethod.PATCH, "/trainer/branding", _OK, _NO, _NO, _NO, _NO, {}),
    Row(HTTPMethod.POST, "/trainer/branding/logo/upload-url", _BAD, _NO, _NO, _NO, _NO, {}),
    Row(HTTPMethod.POST, "/trainer/branding/logo/confirm", _BAD, _NO, _NO, _NO, _NO, {}),
    Row(HTTPMethod.POST, "/trainer/share-links", _BAD, _NO, _NO, _NO, _NO, {}),
    Row(HTTPMethod.GET, "/trainer/share-links", _OK, _NO, _NO, _NO, _NO),
    Row(HTTPMethod.DELETE, f"/trainer/share-links/{_MISSING}", _GONE, _NO, _NO, _NO, _NO),
    Row(HTTPMethod.GET, "/trainer/coaches", _OK, _NO, _NO, _NO, _NO),
    Row(HTTPMethod.POST, f"/trainer/coaches/{_MISSING}/deactivate", _GONE, _NO, _NO, _NO, _NO),
    Row(
        HTTPMethod.GET,
        f"/trainer/coaches/{_MISSING}/availability",
        _GONE,
        _GONE,
        _GONE,
        _GONE,
        _GONE,
        anonymous=_GONE,
    ),
    Row(HTTPMethod.DELETE, f"/trainer/players/{_MISSING}", _GONE, _NO, _NO, _NO, _NO),
    Row(HTTPMethod.GET, f"/trainer/players/{_MISSING}/availability", _GONE, _NO, _NO, _NO, _NO),
    Row(HTTPMethod.POST, "/trainer/events", _BAD, _NO, _NO, _NO, _NO, {}),
    Row(HTTPMethod.GET, "/events", _NO, _NO, _OK, _OK, _NO),
    Row(HTTPMethod.POST, f"/events/{_MISSING}/rsvp", _NO, _NO, _GONE, _GONE, _NO),
    Row(HTTPMethod.GET, "/content", _NO, _NO, _OK, _OK, _NO),
    Row(HTTPMethod.GET, "/me/payment-methods", _NO, _NO, _OK, _NO, _NO),
    Row(HTTPMethod.POST, "/me/payment-methods", _NO, _NO, _BAD, _NO, _NO, {}),
    Row(HTTPMethod.DELETE, f"/me/payment-methods/{_MISSING}", _NO, _NO, _GONE, _NO, _NO),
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
    Row(HTTPMethod.GET, "/me/approvals", _NO, _NO, _OK, _NO, _NO),
    Row(HTTPMethod.POST, f"{_APPROVAL}/approve", _NO, _NO, _GONE, _NO, _NO, headers=_KEY),
    Row(HTTPMethod.POST, f"{_APPROVAL}/deny", _NO, _NO, _GONE, _NO, _NO, {}, headers=_KEY),
    Row(HTTPMethod.GET, "/me/availability", _NO, _OK, _OK, _OK, _NO),
    Row(HTTPMethod.PUT, "/me/availability", _NO, _BAD, _BAD, _BAD, _NO, {}),
    Row(HTTPMethod.GET, f"{_PLAYER}/availability", _NO, _NO, _GONE, _GONE, _NO),
    Row(HTTPMethod.PUT, f"{_PLAYER}/availability", _NO, _NO, _GONE, _GONE, _NO, {"windows": []}),
    Row(
        HTTPMethod.POST, "/me/email-change", _ACCEPTED, _ACCEPTED, _ACCEPTED, _NO, _ACCEPTED, _EMAIL
    ),
    Row(HTTPMethod.PUT, "/me/avatar", _BAD, _BAD, _BAD, _BAD, _BAD, {}),
    Row(HTTPMethod.POST, "/me/avatar/confirm", _BAD, _BAD, _BAD, _BAD, _BAD, {}),
    Row(HTTPMethod.GET, "/admin/users", _NO, _NO, _NO, _NO, _OK),
    Row(HTTPMethod.GET, _ADMIN, _NO, _NO, _NO, _NO, _GONE),
    Row(
        HTTPMethod.GET,
        f"{_ADMIN}/availability",
        _GONE,
        _GONE,
        _GONE,
        _GONE,
        _GONE,
        anonymous=_GONE,
    ),
    Row(HTTPMethod.PATCH, _ADMIN, _NO, _NO, _NO, _NO, _GONE, {}),
    Row(HTTPMethod.DELETE, _ADMIN, _NO, _NO, _NO, _NO, _GONE, {}),
    Row(HTTPMethod.POST, "/admin/users/trainers", _NO, _NO, _NO, _NO, _BAD, {}),
    Row(
        HTTPMethod.POST,
        f"{_ADMIN}/impersonate",
        _NO,
        _NO,
        _NO,
        _NO,
        _GONE,
        {"reason": "ticket 4711"},
    ),
    Row(HTTPMethod.POST, f"{_ADMIN}/resend-invite", _NO, _NO, _NO, _NO, _GONE),
    Row(HTTPMethod.POST, f"{_ADMIN}/deactivate", _NO, _NO, _NO, _NO, _GONE, {}),
    Row(HTTPMethod.POST, f"{_ADMIN}/reactivate", _NO, _NO, _NO, _NO, _GONE, {}),
]

# Routes without a row. Their guards are still enforced by tests/unit/test_route_guards.py.
_OUTSIDE_MATRIX = {
    # no token needed, or the token in the body is the credential
    "POST /auth/login",
    "POST /auth/register",
    "POST /auth/refresh",
    "POST /auth/setup",
    "POST /auth/password-reset/request",
    "POST /auth/password-reset/confirm",
    "POST /auth/verify-email",
    "POST /auth/email-change/confirm",
    "GET /public/share-links/{code}",
    "GET /public/coaches/{coach_id}",
    "GET /public/trainers/{slug}/branding",
    # open to every signed-in caller
    "POST /auth/logout",
    "POST /auth/verify-email/resend",
    "GET /me",
    "PATCH /me",
    "POST /me/password",
    # depends on an impersonation session, not on the role
    "POST /auth/impersonation/exit",
}


def test__permission_matrix__covers_every_route(
    settings: Settings, monkeypatch: MonkeyPatch
) -> None:
    production = settings.model_copy(update={"environment": "production"})  # no docs routes
    monkeypatch.setattr("src.main.get_settings", lambda: production)
    routes = [
        (route.method, route.path.removeprefix("/api/v1")) for route in app_routes(create_app())
    ]

    unlisted = [
        f"{method} {path}"
        for method, path in routes
        if f"{method} {path}" not in _OUTSIDE_MATRIX
        and not any(row.method == method and _matches(path, row.path) for row in _MATRIX)
    ]
    stale = _OUTSIDE_MATRIX - {f"{method} {path}" for method, path in routes}

    assert unlisted == []
    assert stale == set()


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
    expected = row.anonymous if caller is Caller.ANONYMOUS else getattr(row, caller)

    response = await client.request(
        row.method, f"/api/v1{row.path}", headers=headers | row.headers, json=row.body
    )

    assert response.status_code == expected, response.text
    if expected == HTTPStatus.FORBIDDEN:
        open_to_child_parent = caller is Caller.CHILD and row.player != HTTPStatus.FORBIDDEN
        error_code = ErrorCode.CHILD_FORBIDDEN if open_to_child_parent else ErrorCode.FORBIDDEN
        assert response.json()["error_code"] == error_code


@mark.parametrize(
    ("caller", "status", "code"),
    [
        (Caller.CHILD, HTTPStatus.FORBIDDEN, ErrorCode.CHILD_CANNOT_REDEEM),
        # Documented deviation from section 6 (api-designer-spec): 409, not 403.
        (Caller.TRAINER, HTTPStatus.CONFLICT, ErrorCode.WRONG_LINK_KIND),
        (Caller.SUPER_ADMIN, HTTPStatus.CONFLICT, ErrorCode.WRONG_LINK_KIND),
    ],
)
async def test__permission_matrix__share_link_consumption(
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    clock: FrozenClock,
    caller: Caller,
    status: HTTPStatus,
    code: ErrorCode,
) -> None:
    headers = await _sign_in(client, db_session, hasher, clock, caller)
    owner = await create_trainer(db_session, hasher, email="other@example.com", slug="other")
    link = await create_share_link(db_session, owner)

    response = await client.post(f"/api/v1/auth/register?share_code={link.code}", headers=headers)

    assert (response.status_code, response.json()["error_code"]) == (status, code)


def _matches(template: str, path: str) -> bool:
    """Whether the concrete `path` of a row is an instance of the route's path template."""
    pattern = "[^/]+".join(escape(part) for part in split(r"\{[^}]*\}", template))
    return fullmatch(pattern, path) is not None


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
