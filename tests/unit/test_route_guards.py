"""Every route is guarded by construction: an unguarded one fails here.

A route needs the password-change gate unless it is listed below with the reason. On top of
that, `/admin` routes need the admin guard and `/trainer` routes a role and a tenant scope.
"""

from pytest import MonkeyPatch, fixture

from src.api.deps import get_gated_principal, get_principal, require_admin, require_tenant_scope
from src.core.config import Settings
from src.main import create_app
from tests.helpers import AppRoute, app_routes

_ADMIN_PREFIX = "/api/v1/admin/"
_TRAINER_PREFIX = "/api/v1/trainer/"

# (method, path) -> why no access token is required
_PUBLIC_ROUTES = {
    ("GET", "/api/v1/openapi.json"): "API schema, served only when docs are enabled",
    ("GET", "/api/v1/docs"): "Swagger UI, served only when docs are enabled",
    ("GET", "/docs/oauth2-redirect"): "Swagger UI helper page",
    ("POST", "/api/v1/auth/login"): "issues the tokens",
    ("POST", "/api/v1/auth/register"): "anonymous sign-up; a sent token is checked by the handler",
    ("POST", "/api/v1/auth/refresh"): "the refresh token is the credential",
    ("POST", "/api/v1/auth/setup"): "the invite token is the credential",
    ("POST", "/api/v1/auth/password-reset/request"): "the caller cannot sign in",
    ("POST", "/api/v1/auth/password-reset/confirm"): "the reset token is the credential",
    ("POST", "/api/v1/auth/verify-email"): "the emailed token is the credential",
    ("POST", "/api/v1/auth/email-change/confirm"): "the emailed token is the credential",
    ("GET", "/api/v1/public/share-links/{code}"): "preview before sign-up",
    ("GET", "/api/v1/public/coaches/{coach_id}"): "public coach profile (FR-043)",
    ("GET", "/api/v1/public/trainers/{slug}/branding"): "sign-up page branding (FR-053)",
}
# (method, path) -> why a pending forced password change does not block it
_UNGATED_ROUTES = {
    ("GET", "/api/v1/me"): "the client reads that the change is pending",
    ("POST", "/api/v1/me/password"): "performs the change",
    ("POST", "/api/v1/auth/logout"): "signing out must always work",
    ("POST", "/api/v1/auth/impersonation/exit"): "ending impersonation must always work",
}


@fixture
def routes(settings: Settings, monkeypatch: MonkeyPatch) -> list[AppRoute]:
    """The app outside production, so the docs routes are listed too."""
    local = settings.model_copy(update={"environment": "local"})
    monkeypatch.setattr("src.main.get_settings", lambda: local)
    return app_routes(create_app())


def test__route_guards__routes_require_gated_authentication(routes: list[AppRoute]) -> None:
    exempt = _PUBLIC_ROUTES.keys() | _UNGATED_ROUTES.keys()

    unguarded = [
        (route.method, route.path)
        for route in routes
        if (route.method, route.path) not in exempt and get_gated_principal not in route.calls
    ]

    assert unguarded == []


def test__route_guards__ungated_routes_still_require_authentication(
    routes: list[AppRoute],
) -> None:
    unauthenticated = [
        (route.method, route.path)
        for route in routes
        if (route.method, route.path) in _UNGATED_ROUTES and get_principal not in route.calls
    ]

    assert unauthenticated == []


def test__route_guards__exemptions_name_existing_routes(routes: list[AppRoute]) -> None:
    registered = {(route.method, route.path) for route in routes}

    stale = (_PUBLIC_ROUTES.keys() | _UNGATED_ROUTES.keys()) - registered

    assert stale == set()


def test__route_guards__admin_routes_require_admin(routes: list[AppRoute]) -> None:
    admin_routes = [route for route in routes if route.path.startswith(_ADMIN_PREFIX)]

    unguarded = [
        (route.method, route.path) for route in admin_routes if require_admin not in route.calls
    ]

    assert admin_routes
    assert unguarded == []


def test__route_guards__trainer_routes_require_role_and_tenant_scope(
    routes: list[AppRoute],
) -> None:
    trainer_routes = [route for route in routes if route.path.startswith(_TRAINER_PREFIX)]

    unguarded = [
        (route.method, route.path)
        for route in trainer_routes
        if require_tenant_scope not in route.calls
        or not any(_is_role_guard(call) for call in route.calls)
    ]

    assert trainer_routes
    assert unguarded == []


def _is_role_guard(call: object) -> bool:
    # `require_role` returns a new closure per route, so identity cannot be compared.
    return getattr(call, "__qualname__", "").startswith("require_role.")
