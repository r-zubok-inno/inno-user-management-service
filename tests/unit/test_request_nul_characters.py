from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pytest import mark

from src.api.v1.common.schemas import NoNulStr, StrictRequest


class _Child(StrictRequest):
    name: str


class _Body(StrictRequest):
    title: str | None = None
    child: _Child | None = None


@mark.parametrize(
    ("body", "params", "expected_location"),
    [
        ({"title": "a\x00b"}, {}, ["body", "title"]),
        ({"title": "\x00"}, {}, ["body", "title"]),
        ({"child": {"name": "a\x00b"}}, {}, ["body", "child", "name"]),
        ({}, {"query": "a\x00b"}, ["query", "query"]),
    ],
)
async def test__request_strings__nul_character_is_rejected(
    body: dict[str, object], params: dict[str, str], expected_location: list[str]
) -> None:
    app = FastAPI()

    @app.post("/echo")
    async def echo(payload: _Body, query: NoNulStr | None = None) -> None:
        return None

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/echo", json=body, params=params)

    assert [error["loc"] for error in response.json()["detail"]] == [expected_location]
