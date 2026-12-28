"""The published schema: every error has the envelope, its codes and one example per code."""

from typing import Any

from fastapi import FastAPI
from pydantic import BaseModel
from pytest import MonkeyPatch, fixture, mark, raises

from src.api.openapi import GUARD_CODES
from src.api.openapi_examples import EXAMPLES
from src.api.v1.common.schemas import ErrorResponse
from src.core.config import Settings
from src.main import create_app
from tests.helpers import app_routes

_ERROR_REF = "#/components/schemas/ErrorResponse"
# Dependencies of `src/api/deps.py` that reject no request by themselves.
_NEUTRAL_DEPENDENCIES = {
    "get_auth_service",
    "get_job_queue",
    "get_profile_service",
    "get_request_context",
    "get_session",
    "get_state",
    "require_super_admin_scope",  # its codes come from `require_admin` below it
}


@fixture
def app(settings: Settings, monkeypatch: MonkeyPatch) -> FastAPI:
    monkeypatch.setattr("src.main.get_settings", lambda: settings)
    return create_app()


@fixture
def schema(app: FastAPI) -> dict[str, Any]:
    return app.openapi()


def test__openapi__every_error_response_has_the_envelope_and_an_example_per_code(
    schema: dict[str, Any],
) -> None:
    broken = []
    for path, method, status, response in _error_responses(schema):
        media = response["content"]["application/json"]
        codes = response["description"].split(", ")
        if media["schema"] != {"$ref": _ERROR_REF} or sorted(media.get("examples", {})) != codes:
            broken.append((path, method, status))

    assert broken == []


@mark.parametrize(
    ("method", "path", "status", "code"),
    [
        ("get", "/api/v1/me/players/{player_id}", "401", "UNAUTHENTICATED"),
        ("get", "/api/v1/me/players/{player_id}", "401", "IMPERSONATION_EXPIRED"),
        ("get", "/api/v1/me/players/{player_id}", "403", "FORBIDDEN"),
        ("get", "/api/v1/me/players/{player_id}", "403", "PASSWORD_CHANGE_REQUIRED"),
        ("get", "/api/v1/me/players/{player_id}", "422", "VALIDATION_ERROR"),
        ("get", "/api/v1/me/players/{player_id}", "429", "RATE_LIMITED"),
        ("get", "/api/v1/me/players/{player_id}", "503", "AUDIT_UNAVAILABLE"),
        ("get", "/api/v1/trainer/coaches", "404", "CONTEXT_NOT_LINKED"),
        ("get", "/api/v1/admin/users", "403", "IMPERSONATION_FORBIDDEN"),
        ("post", "/api/v1/auth/refresh", "429", "RATE_LIMITED"),
        ("get", "/api/v1/admin/users/{user_id}/availability", "404", "NOT_FOUND"),
        ("post", "/api/v1/auth/register", "401", "IMPERSONATION_EXPIRED"),
        ("post", "/api/v1/auth/register", "503", "AUDIT_UNAVAILABLE"),
        ("get", "/api/v1/me", "404", "NOT_FOUND"),
        ("patch", "/api/v1/me", "404", "NOT_FOUND"),
    ],
)
def test__openapi__error_codes_are_listed(
    schema: dict[str, Any], method: str, path: str, status: str, code: str
) -> None:
    assert code in schema["paths"][path][method]["responses"][status]["description"].split(", ")


def test__openapi__validation_error_needs_request_input(schema: dict[str, Any]) -> None:
    without_input = [
        (path, method)
        for path, method, status, response in _error_responses(schema)
        if "VALIDATION_ERROR" in response["description"].split(", ")
        and not {"parameters", "requestBody"} & set(schema["paths"][path][method])
    ]

    assert without_input == []


def test__openapi__framework_validation_shape_is_gone(schema: dict[str, Any]) -> None:
    assert "HTTPValidationError" not in schema["components"]["schemas"]
    assert "ValidationError" not in schema["components"]["schemas"]


def test__openapi__every_json_body_has_an_example(schema: dict[str, Any]) -> None:
    components = schema["components"]["schemas"]
    missing = set()
    for operations in schema["paths"].values():
        for operation in operations.values():
            bodies = [operation.get("requestBody", {})] + [
                response for status, response in operation["responses"].items() if int(status) < 400
            ]
            for body in bodies:
                media = body.get("content", {}).get("application/json", {})
                for name in _referenced(media.get("schema", {})):
                    if "examples" not in components[name]:
                        missing.add(name)

    assert missing == set()


@mark.parametrize("model", list(EXAMPLES), ids=lambda model: model.__name__)
def test__openapi__example_matches_its_model(model: type[BaseModel]) -> None:
    model.model_validate(EXAMPLES[model])


def test__openapi__every_guard_dependency_is_mapped_or_neutral(app: FastAPI) -> None:
    deps = {
        call: str(getattr(call, "__qualname__", call))
        for route in app_routes(app)
        for call in route.calls
        if getattr(call, "__module__", None) == "src.api.deps"
    }
    unmapped = {
        name
        for call, name in deps.items()
        if call not in GUARD_CODES
        and not name.startswith("require_role.")
        and name not in _NEUTRAL_DEPENDENCIES
    }

    assert unmapped == set()


def test__openapi__failed_build_fails_again(app: FastAPI) -> None:
    app.add_api_route(
        "/broken",
        _no_content,
        responses={409: {"model": ErrorResponse, "description": "free text"}},
    )

    for _ in range(2):
        with raises(ValueError):
            app.openapi()


def test__openapi__route_added_after_a_build_is_completed(app: FastAPI) -> None:
    app.openapi()
    app.add_api_route("/late/{item_id}", _read_item)

    responses = app.openapi()["paths"]["/late/{item_id}"]["get"]["responses"]

    assert responses["422"]["description"] == "VALIDATION_ERROR"


async def _no_content() -> None:
    return None


async def _read_item(item_id: str) -> None:
    return None


def _referenced(node: dict[str, Any]) -> list[str]:
    """Component names of a body schema, including the members of a union or nullable body."""
    if "$ref" in node:
        return [node["$ref"].rsplit("/", 1)[-1]]
    return [name for member in node.get("anyOf", []) for name in _referenced(member)]


def _error_responses(schema: dict[str, Any]) -> list[tuple[str, str, str, dict[str, Any]]]:
    return [
        (path, method, status, response)
        for path, operations in schema["paths"].items()
        for method, operation in operations.items()
        for status, response in operation["responses"].items()
        if int(status) >= 400
    ]
