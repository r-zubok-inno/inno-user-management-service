from http import HTTPStatus

from httpx import AsyncClient
from pytest import mark
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.security import PasswordHasher
from tests.e2e.conftest import bearer, login
from tests.fakes.storage import InMemoryObjectStorage
from tests.helpers import create_trainer

pytestmark = mark.integration

_PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + (64).to_bytes(4) * 2 + b"0" * 100  # 64 x 64
_BRANDING = "/api/v1/trainer/branding"
_UPLOAD_URL = f"{_BRANDING}/logo/upload-url"
_CONFIRM = f"{_BRANDING}/logo/confirm"
_PUBLIC = "/api/v1/public/trainers/acme/branding"
_UPLOAD_BODY = {"content_type": "image/png", "size_bytes": 108}


async def test__branding_routes__upload_confirm_then_public_read(
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    object_storage: InMemoryObjectStorage,
) -> None:
    await create_trainer(db_session, hasher, email="t@example.com")
    headers = bearer((await login(client, "t@example.com"))["access_token"])

    upload = (await client.post(_UPLOAD_URL, json=_UPLOAD_BODY, headers=headers)).json()
    object_storage.put(upload["object_key"], _PNG)
    confirmed = await client.post(
        _CONFIRM, json={"object_key": upload["object_key"]}, headers=headers
    )
    patched = await client.patch(
        _BRANDING,
        json={"primary_colour": "#112233", "website": "https://acme.test"},
        headers=headers,
    )
    public = await client.get(_PUBLIC)

    [published] = object_storage.objects  # the key is new on every publish attempt
    logo_url = object_storage.url_for(published)
    assert confirmed.status_code == HTTPStatus.OK, confirmed.text
    assert patched.json()["website"] == "https://acme.test/"
    assert public.json() == {
        "business_name": "Acme Tennis",
        "logo_url": logo_url,
        "primary_colour": "#112233",
        "secondary_colour": None,
    }
    assert public.headers["Cache-Control"] == "public, max-age=300"


@mark.parametrize(
    ("body", "field"),
    [
        ({"primary_colour": "red"}, "primary_colour"),
        ({"business_name": None}, "business_name"),
        ({"slug": "other"}, "slug"),
        ({"website": "javascript:alert(1)"}, "website"),
        ({"website": f"https://acme.test/{'a' * 250}"}, "website"),
    ],
    ids=["bad_colour", "null_name", "unknown_field", "unsafe_scheme", "long_website"],
)
async def test__branding_routes__invalid_change_is_422(
    body: dict[str, str | None],
    field: str,
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
) -> None:
    await create_trainer(db_session, hasher, email="t@example.com")
    headers = bearer((await login(client, "t@example.com"))["access_token"])

    response = await client.patch(_BRANDING, json=body, headers=headers)

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert response.json()["details"][0]["field"] == field


async def test__branding_routes__foreign_object_key_is_404_and_changes_nothing(
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    object_storage: InMemoryObjectStorage,
) -> None:
    await create_trainer(db_session, hasher, email="a@example.com", slug="a")
    await create_trainer(db_session, hasher, email="b@example.com", slug="b")
    attacker = bearer((await login(client, "a@example.com"))["access_token"])
    owner = bearer((await login(client, "b@example.com"))["access_token"])
    upload = (await client.post(_UPLOAD_URL, json=_UPLOAD_BODY, headers=owner)).json()
    object_storage.put(upload["object_key"], _PNG)

    foreign = await client.post(
        _CONFIRM, json={"object_key": upload["object_key"]}, headers=attacker
    )
    owner_view = await client.get(_BRANDING, headers=owner)

    assert foreign.status_code == HTTPStatus.NOT_FOUND
    assert owner_view.json()["logo_url"] is None
    assert upload["object_key"] in object_storage.objects


async def test__branding_routes__unknown_slug_is_404(client: AsyncClient) -> None:
    response = await client.get("/api/v1/public/trainers/nobody/branding")

    assert (response.status_code, response.json()["error_code"]) == (
        HTTPStatus.NOT_FOUND,
        "NOT_FOUND",
    )
