"""Completes the generated schema with what the framework cannot know.

Error codes raised by guards are derived from each route's dependency tree, so a new route
documents them without repeating them in `responses=`.
"""

from collections.abc import Iterator
from http import HTTPStatus
from re import sub
from typing import Any

from fastapi import FastAPI
from fastapi.dependencies.models import Dependant
from fastapi.routing import iter_route_contexts

from src.api.deps import (
    forbid_impersonated_admin,
    forbid_impersonation,
    get_gated_principal,
    get_optional_principal,
    get_principal,
    ip_rate_limit,
    register_rate_limit,
    require_admin,
    require_parent,
    require_tenant_scope,
)
from src.api.hidden import DISCLOSED_CODES
from src.api.openapi_examples import EXAMPLES
from src.core.errors import ErrorCode, status_for

_ERROR_REF = "#/components/schemas/ErrorResponse"
_EXAMPLE_REQUEST_ID = "3f2b9c0a8d1e4f6a9b7c5d2e1a0f4b8c"
_SIGNED_IN = (
    ErrorCode.UNAUTHENTICATED,
    ErrorCode.IMPERSONATION_EXPIRED,
    ErrorCode.RATE_LIMITED,
    ErrorCode.AUDIT_UNAVAILABLE,  # impersonated requests are fail-closed on the audit row
)
GUARD_CODES: dict[object, tuple[ErrorCode, ...]] = {
    get_principal: _SIGNED_IN,
    get_gated_principal: (ErrorCode.PASSWORD_CHANGE_REQUIRED,),
    get_optional_principal: (*_SIGNED_IN, ErrorCode.PASSWORD_CHANGE_REQUIRED),
    require_admin: (ErrorCode.FORBIDDEN, ErrorCode.IMPERSONATION_FORBIDDEN),
    require_tenant_scope: (ErrorCode.CONTEXT_NOT_LINKED,),
    forbid_impersonation: (ErrorCode.IMPERSONATION_FORBIDDEN,),
    forbid_impersonated_admin: (ErrorCode.IMPERSONATION_FORBIDDEN,),
    ip_rate_limit: (ErrorCode.RATE_LIMITED,),
    register_rate_limit: (ErrorCode.RATE_LIMITED,),
    require_parent: (ErrorCode.CHILD_FORBIDDEN,),
}
# Operations served by `HiddenRoute`.
_HIDDEN_OPERATIONS = frozenset({"admin_coach_availability", "trainer_coach_availability"})


def install_openapi(app: FastAPI) -> None:
    build_default = app.openapi
    completed: dict[str, Any] | None = None

    def _build() -> dict[str, Any]:
        nonlocal completed
        # FastAPI decides when to rebuild (a route was added); its dict is mutated in place.
        schema = build_default()
        if schema is not completed:
            try:
                _complete_errors(app, schema)
                _add_examples(schema)
            except Exception:
                app.openapi_schema = None  # never serve a half-rewritten schema later
                raise
            completed = schema
        return schema

    app.openapi = _build  # type: ignore[method-assign]


def _complete_errors(app: FastAPI, schema: dict[str, Any]) -> None:
    for context in iter_route_contexts(app.routes):
        operations = schema["paths"].get(context.path or "", {})
        guard_codes = _guard_codes(getattr(context, "dependant", None))
        for method in context.methods or set():
            operation = operations.get(method.lower())
            if operation is not None:
                _rewrite_errors(operation, guard_codes)
    for unused in ("HTTPValidationError", "ValidationError"):
        schema["components"]["schemas"].pop(unused, None)


def _rewrite_errors(operation: dict[str, Any], guard_codes: set[str]) -> None:
    codes = set(guard_codes)
    if "parameters" in operation or "requestBody" in operation:
        codes.add(ErrorCode.VALIDATION_ERROR.value)
    responses = operation["responses"]
    for status, response in list(responses.items()):
        if int(status) < HTTPStatus.BAD_REQUEST:
            continue
        media = response.get("content", {}).get("application/json", {})
        if media.get("schema") == {"$ref": _ERROR_REF}:
            codes.update(response["description"].split(", "))
        del responses[status]  # FastAPI's default 422 has another shape and is rebuilt
    if operation.get("operationId") in _HIDDEN_OPERATIONS:
        codes = {
            code
            for code in codes
            if ErrorCode(code) in DISCLOSED_CODES
            or status_for(ErrorCode(code)) not in (HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN)
        }
    grouped: dict[HTTPStatus, list[ErrorCode]] = {}
    for code in sorted(ErrorCode(name) for name in codes):
        status_value = status_for(code)
        if status_value is not None:
            grouped.setdefault(status_value, []).append(code)
    for status_value, names in sorted(grouped.items()):
        responses[str(status_value.value)] = _error_response(status_value, names)


def _error_response(status: HTTPStatus, codes: list[ErrorCode]) -> dict[str, Any]:
    return {
        "description": ", ".join(code.value for code in codes),
        "content": {
            "application/json": {
                "schema": {"$ref": _ERROR_REF},
                "examples": {code.value: {"value": _error_example(status, code)} for code in codes},
            }
        },
    }


def _error_example(status: HTTPStatus, code: ErrorCode) -> dict[str, Any]:
    return {
        "status_code": status.value,
        "error": status.phrase,
        "error_code": code.value,
        "message": f"{code.value.replace('_', ' ').capitalize()}.",
        "details": None,
        "request_id": _EXAMPLE_REQUEST_ID,
    }


def _guard_codes(dependant: Dependant | None) -> set[str]:
    codes: set[str] = set()
    for call in _dependency_calls(dependant):
        codes.update(code.value for code in GUARD_CODES.get(call, ()))
        # `require_role` returns a new closure per route, so it is matched by name.
        if getattr(call, "__qualname__", "").startswith("require_role."):
            codes.add(ErrorCode.FORBIDDEN.value)
    return codes


def _dependency_calls(dependant: Dependant | None) -> Iterator[object]:
    for child in dependant.dependencies if dependant else []:
        yield child.call
        yield from _dependency_calls(child)


def _add_examples(schema: dict[str, Any]) -> None:
    components = schema["components"]["schemas"]
    for model, example in EXAMPLES.items():
        # FastAPI's component name of a generic: `CursorPage[X]` -> `CursorPage_X_`.
        name = sub(r"[^a-zA-Z0-9.\-_]", "_", model.__name__)
        if name in components:
            components[name]["examples"] = [example]
