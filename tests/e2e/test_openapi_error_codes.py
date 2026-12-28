from http import HTTPStatus

from httpx import AsyncClient
from pytest import mark

_ERROR_SCHEMA = {"$ref": "#/components/schemas/ErrorResponse"}
_APPROVAL = "/api/v1/me/approvals/{approval_id}"
_BRANDING = "/api/v1/trainer/branding"


@mark.parametrize(
    ("path", "method"),
    [
        ("/api/v1/me/approvals", "get"),
        (f"{_APPROVAL}/approve", "post"),
        (f"{_APPROVAL}/deny", "post"),
        (_BRANDING, "get"),
        (_BRANDING, "patch"),
        (f"{_BRANDING}/logo/upload-url", "post"),
        (f"{_BRANDING}/logo/confirm", "post"),
    ],
)
async def test__openapi__lists_password_change_required(
    client: AsyncClient, path: str, method: str
) -> None:
    schema = (await client.get("/api/v1/openapi.json")).json()

    forbidden = schema["paths"][path][method]["responses"][str(HTTPStatus.FORBIDDEN.value)]

    assert "PASSWORD_CHANGE_REQUIRED" in forbidden["description"]


@mark.parametrize("path", ["/api/v1/me/approvals", "/api/v1/public/trainers/{slug}/branding"])
async def test__openapi__validation_errors_use_the_error_envelope(
    client: AsyncClient, path: str
) -> None:
    schema = (await client.get("/api/v1/openapi.json")).json()

    responses = schema["paths"][path]["get"]["responses"]
    invalid = responses[str(HTTPStatus.UNPROCESSABLE_ENTITY.value)]

    assert invalid["content"]["application/json"]["schema"] == _ERROR_SCHEMA
