from http import HTTPStatus

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel, ConfigDict

from src.api.errors import register_exception_handlers
from src.api.middleware import request_id_middleware
from src.core.errors import DomainError, ErrorCode


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")
    password: str


def _build_app() -> FastAPI:
    app = FastAPI()
    app.middleware("http")(request_id_middleware)
    register_exception_handlers(app)

    @app.get("/domain")
    async def domain() -> None:
        raise DomainError(ErrorCode.CONTEXT_NOT_LINKED, "No active link.")

    @app.get("/limited")
    async def limited() -> None:
        raise DomainError(ErrorCode.RATE_LIMITED, "Slow down.", headers={"Retry-After": "7"})

    @app.post("/body")
    async def body(payload: _Body) -> None: ...

    @app.get("/boom")
    async def boom() -> None:
        raise RuntimeError("secret internal detail")

    return app


async def _client() -> AsyncClient:
    return AsyncClient(
        transport=ASGITransport(app=_build_app(), raise_app_exceptions=False),
        base_url="http://test",
    )


async def test__domain_error__renders_envelope_with_request_id() -> None:
    async with await _client() as client:
        response = await client.get("/domain", headers={"X-Request-Id": "req-12345678"})

    assert response.status_code == HTTPStatus.NOT_FOUND
    assert response.headers["X-Request-Id"] == "req-12345678"
    assert response.json() == {
        "status_code": 404,
        "error": "Not Found",
        "error_code": "CONTEXT_NOT_LINKED",
        "message": "No active link.",
        "details": None,
        "request_id": "req-12345678",
    }


async def test__rate_limited__sets_retry_after_header() -> None:
    async with await _client() as client:
        response = await client.get("/limited")

    assert response.status_code == HTTPStatus.TOO_MANY_REQUESTS
    assert response.headers["Retry-After"] == "7"


async def test__validation_error__does_not_echo_input() -> None:
    async with await _client() as client:
        response = await client.post("/body", json={"password": "hunter2-hunter2", "extra": 1})

    body = response.json()
    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert body["error_code"] == "VALIDATION_ERROR"
    assert body["details"] == [
        {"field": "extra", "message": "Extra inputs are not permitted", "code": "extra_forbidden"}
    ]
    assert "hunter2" not in response.text


async def test__unhandled_error__is_generic_500() -> None:
    async with await _client() as client:
        response = await client.get("/boom")

    body = response.json()
    assert response.status_code == HTTPStatus.INTERNAL_SERVER_ERROR
    assert body["error_code"] == "INTERNAL_ERROR"
    assert "secret internal detail" not in response.text
    assert response.headers["X-Request-Id"]


async def test__request_id_middleware__replaces_malformed_inbound_id() -> None:
    async with await _client() as client:
        response = await client.get("/domain", headers={"X-Request-Id": "bad id\twith space"})

    assert response.headers["X-Request-Id"] != "bad id\twith space"
    assert response.json()["request_id"] == response.headers["X-Request-Id"]
