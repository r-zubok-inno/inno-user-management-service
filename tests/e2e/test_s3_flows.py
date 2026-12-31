"""Both two-phase upload flows against a local S3-compatible server."""

from http import HTTPStatus

from httpx import AsyncClient
from pytest import mark
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.state import AppState
from src.core.security import PasswordHasher
from src.integrations.s3_storage import S3ObjectStorage
from tests.e2e.conftest import bearer, login
from tests.helpers import create_trainer, create_user

pytestmark = mark.integration

_PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + (64).to_bytes(4) * 2 + b"0" * 100  # 64 x 64
_UPLOAD_BODY = {"content_type": "image/png", "size_bytes": len(_PNG)}
_LOGO = "/api/v1/trainer/branding/logo"


async def test__s3_flows__avatar_upload_confirm_and_download(
    client: AsyncClient,
    app_state: AppState,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    s3_storage: S3ObjectStorage,
) -> None:
    app_state.object_storage = s3_storage
    await create_user(db_session, hasher, email="player@example.com")
    headers = bearer((await login(client, "player@example.com"))["access_token"])

    upload = (await client.put("/api/v1/me/avatar", json=_UPLOAD_BODY, headers=headers)).json()
    async with AsyncClient() as http:
        await http.put(upload["upload_url"], content=_PNG, headers=upload["required_headers"])
        confirmed = await client.post(
            "/api/v1/me/avatar/confirm",
            json={"avatar_key": upload["avatar_key"]},
            headers=headers,
        )
        downloaded = await http.get(confirmed.json()["avatar_url"])

    assert confirmed.status_code == HTTPStatus.OK, confirmed.text
    assert downloaded.content == _PNG


async def test__s3_flows__logo_upload_and_confirm_publishes_under_logos(
    client: AsyncClient,
    app_state: AppState,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    s3_storage: S3ObjectStorage,
) -> None:
    app_state.object_storage = s3_storage
    await create_trainer(db_session, hasher, email="t@example.com")
    headers = bearer((await login(client, "t@example.com"))["access_token"])

    upload = (await client.post(f"{_LOGO}/upload-url", json=_UPLOAD_BODY, headers=headers)).json()
    async with AsyncClient() as http:
        await http.put(upload["upload_url"], content=_PNG, headers=upload["required_headers"])
    confirmed = await client.post(
        f"{_LOGO}/confirm", json={"object_key": upload["object_key"]}, headers=headers
    )

    assert confirmed.status_code == HTTPStatus.OK, confirmed.text
    assert "/logos/" in confirmed.json()["logo_url"]
