"""Every new route is guarded by construction: an unguarded one fails here."""

from collections.abc import Iterator

from fastapi.dependencies.models import Dependant
from fastapi.routing import iter_route_contexts
from pytest import MonkeyPatch, fixture

from src.api.deps import get_principal, require_tenant_scope
from src.core.config import Settings
from src.main import create_app

_TRAINER_PREFIX = "/api/v1/trainer/"
_ME_PATH = "/api/v1/me"
_UNGUARDED_ME_PATHS: frozenset[str] = frozenset()  # add a path only with a written reason


@fixture
def route_dependencies(
    settings: Settings, monkeypatch: MonkeyPatch
) -> list[tuple[str, list[object]]]:
    """(path, every dependency callable in its tree) for each route of the production app."""
    monkeypatch.setattr("src.main.get_settings", lambda: settings)
    # `app.routes` holds lazy router wrappers, so walking it directly would see no API route.
    return [
        (context.path or "", list(_calls(context.dependant)))
        for context in iter_route_contexts(create_app().routes)
        if getattr(context, "dependant", None) is not None
    ]


def test__route_guards__trainer_routes_require_role_and_tenant_scope(
    route_dependencies: list[tuple[str, list[object]]],
) -> None:
    trainer_routes = [
        (path, calls) for path, calls in route_dependencies if path.startswith(_TRAINER_PREFIX)
    ]

    unguarded = [
        path
        for path, calls in trainer_routes
        if require_tenant_scope not in calls or not any(_is_role_guard(call) for call in calls)
    ]

    assert trainer_routes
    assert unguarded == []


def test__route_guards__me_routes_require_authentication(
    route_dependencies: list[tuple[str, list[object]]],
) -> None:
    me_routes = [
        (path, calls)
        for path, calls in route_dependencies
        if path == _ME_PATH or path.startswith(f"{_ME_PATH}/")
    ]

    unguarded = [
        path
        for path, calls in me_routes
        if path not in _UNGUARDED_ME_PATHS
        and get_principal not in calls
        and not any(_is_role_guard(call) for call in calls)
    ]

    assert me_routes
    assert unguarded == []


def _calls(dependant: Dependant) -> Iterator[object]:
    for child in dependant.dependencies:
        yield child.call
        yield from _calls(child)


def _is_role_guard(call: object) -> bool:
    # `require_role` returns a new closure per route, so identity cannot be compared.
    return getattr(call, "__qualname__", "").startswith("require_role.")
