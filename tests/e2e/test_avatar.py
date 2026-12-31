from http import HTTPMethod, HTTPStatus

from httpx import AsyncClient
from pytest import mark
from pytest_mock import MockerFixture
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.state import AppState
from src.core.ports import ObjectStorageError
from src.core.security import PasswordHasher
from src.integrations.stub_gateways import UnconfiguredObjectStorage
from src.models.enums import Role
from tests.e2e.conftest import bearer, login
from tests.fakes.storage import InMemoryObjectStorage
from tests.helpers import create_user

pytestmark = mark.integration

_PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 100
_AVATAR = "/api/v1/me/avatar"
_CONFIRM = "/api/v1/me/avatar/confirm"
_UPLOAD_BODY = {"content_type": "image/png", "size_bytes": 108}


async def test__avatar__upload_then_confirm_exposes_the_url_on_me(
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    object_storage: InMemoryObjectStorage,
) -> None:
    await create_user(db_session, hasher, email="player@example.com")
    headers = bearer((await login(client, "player@example.com"))["access_token"])

    upload = (await client.put(_AVATAR, json=_UPLOAD_BODY, headers=headers)).json()
    object_storage.put(upload["avatar_key"], _PNG)
    confirmed = await client.post(
        _CONFIRM, json={"avatar_key": upload["avatar_key"]}, headers=headers
    )
    me = await client.get("/api/v1/me", headers=headers)

    expected_url = object_storage.url_for(upload["avatar_key"])
    assert set(upload) == {"upload_url", "avatar_key", "required_headers", "expires_at"}
    assert confirmed.status_code == HTTPStatus.OK
    assert confirmed.json() == me.json()["profile"]
    assert confirmed.json()["avatar_url"] == expected_url


@mark.parametrize(
    "body",
    [
        {"content_type": "image/gif", "size_bytes": 10},
        {"content_type": "image/png", "size_bytes": 0},
        {"content_type": "image/png", "size_bytes": 5 * 1024 * 1024 + 1},
    ],
)
async def test__avatar__invalid_upload_request_is_422(
    body: dict[str, str | int],
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
) -> None:
    await create_user(db_session, hasher, email="player@example.com")
    headers = bearer((await login(client, "player@example.com"))["access_token"])

    response = await client.put(_AVATAR, json=body, headers=headers)

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY


async def test__avatar__without_object_storage_is_not_available(
    client: AsyncClient,
    app_state: AppState,
    db_session: AsyncSession,
    hasher: PasswordHasher,
) -> None:
    user = await create_user(db_session, hasher, email="player@example.com")
    headers = bearer((await login(client, "player@example.com"))["access_token"])
    app_state.object_storage = UnconfiguredObjectStorage()
    key = f"avatars/{user.id}/0123456789abcdef0123456789abcdef.png"

    upload = await client.put(_AVATAR, json=_UPLOAD_BODY, headers=headers)
    confirm = await client.post(_CONFIRM, json={"avatar_key": key}, headers=headers)

    assert upload.status_code == HTTPStatus.BAD_GATEWAY
    assert confirm.status_code == HTTPStatus.BAD_GATEWAY
    assert (await client.get("/api/v1/me", headers=headers)).status_code == HTTPStatus.OK


async def test__avatar__failing_object_storage_is_502(
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    object_storage: InMemoryObjectStorage,
    mocker: MockerFixture,
) -> None:
    await create_user(db_session, hasher, email="player@example.com")
    headers = bearer((await login(client, "player@example.com"))["access_token"])
    mocker.patch.object(object_storage, "presign_upload", side_effect=ObjectStorageError)

    response = await client.put(_AVATAR, json=_UPLOAD_BODY, headers=headers)

    assert (response.status_code, response.json()["error_code"]) == (
        HTTPStatus.BAD_GATEWAY,
        "NOT_AVAILABLE",
    )


@mark.parametrize(
    ("method", "url", "body"),
    [
        (HTTPMethod.PUT, _AVATAR, _UPLOAD_BODY),
        (
            HTTPMethod.POST,
            _CONFIRM,
            {"avatar_key": "avatars/any/0123456789abcdef0123456789abcdef.png"},
        ),
    ],
    ids=["upload", "confirm"],
)
async def test__avatar__pending_password_change_is_forbidden(
    method: HTTPMethod,
    url: str,
    body: dict[str, str | int],
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
) -> None:
    await create_user(
        db_session, hasher, email="t@example.com", role=Role.TRAINER, must_change_password=True
    )
    headers = bearer((await login(client, "t@example.com"))["access_token"])

    response = await client.request(method, url, json=body, headers=headers)

    assert (response.status_code, response.json()["error_code"]) == (
        HTTPStatus.FORBIDDEN,
        "PASSWORD_CHANGE_REQUIRED",
    )


async def test__avatar__patch_me_keeps_returning_the_url(
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    object_storage: InMemoryObjectStorage,
) -> None:
    await create_user(db_session, hasher, email="player@example.com")
    headers = bearer((await login(client, "player@example.com"))["access_token"])
    upload = (await client.put(_AVATAR, json=_UPLOAD_BODY, headers=headers)).json()
    object_storage.put(upload["avatar_key"], _PNG)
    await client.post(_CONFIRM, json={"avatar_key": upload["avatar_key"]}, headers=headers)

    response = await client.patch("/api/v1/me", json={"school": "North"}, headers=headers)

    assert response.status_code == HTTPStatus.OK
    assert response.json()["profile"]["avatar_url"] == object_storage.url_for(upload["avatar_key"])
