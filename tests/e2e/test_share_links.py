from http import HTTPStatus

from httpx import AsyncClient
from pytest import mark
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.config import Settings
from src.core.errors import ErrorCode
from src.core.security import PasswordHasher, hmac_hash
from src.models.profiles import ShareLink, ShareLinkEvent, TrainerProfile
from tests.e2e.conftest import bearer, login
from tests.helpers import create_coach, create_share_link, create_trainer, create_user, read

pytestmark = mark.integration

_LINKS = "/api/v1/trainer/share-links"
_PUBLIC = "/api/v1/public/share-links"
_PUBLIC_LIMIT_PER_MINUTE = 300  # decision A3
_USER_AGENT = "share-preview-test/1.0"


async def test__share_links_api__create_preview_list_and_deactivate_round_trip(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    trainer = await create_trainer(db_session, hasher)
    headers = bearer((await login(client, trainer.email))["access_token"])

    created = await client.post(_LINKS, json={"kind": "player_static"}, headers=headers)
    code = created.json()["code"]
    preview = await client.get(f"{_PUBLIC}/{code}")
    listed = await client.get(_LINKS, headers=headers)
    deleted = await client.delete(f"{_LINKS}/{created.json()['id']}", headers=headers)
    preview_after = await client.get(f"{_PUBLIC}/{code}")

    assert created.status_code == HTTPStatus.CREATED
    assert preview.json() == {
        "trainer_business_name": "Acme Tennis",
        "trainer_slug": "acme",
        "logo_url": None,
        "kind": "player_static",
        "is_valid": True,
    }
    assert listed.json() == {"items": [created.json()], "next_cursor": None}
    assert deleted.status_code == HTTPStatus.NO_CONTENT
    assert preview_after.status_code == HTTPStatus.NOT_FOUND
    assert preview_after.json()["error_code"] == "SHARE_LINK_INVALID"


async def test__share_links_api__list_survives_an_erased_target_email(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    trainer = await create_trainer(db_session, hasher)
    headers = bearer((await login(client, trainer.email))["access_token"])
    body = {"kind": "coach_unique", "target_email": "coach@example.com"}
    await client.post(_LINKS, json=body, headers=headers)
    async with db_session.begin():
        await db_session.execute(update(ShareLink).values(target_email="erased+1@invalid"))

    listed = await client.get(_LINKS, headers=headers)

    assert listed.status_code == HTTPStatus.OK
    assert listed.json()["items"][0]["target_email"] == "erased+1@invalid"


@mark.parametrize(
    "body",
    [
        {"kind": "coach_unique"},
        {"kind": "player_static", "target_email": "coach@example.com"},
        {"kind": "player_static", "expires_at": "2030-01-01T00:00:00Z"},
    ],
)
async def test__share_links_api__wrong_shape_is_rejected(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, body: dict[str, str]
) -> None:
    trainer = await create_trainer(db_session, hasher)
    headers = bearer((await login(client, trainer.email))["access_token"])

    response = await client.post(_LINKS, json=body, headers=headers)

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY


async def test__share_links_api__only_trainers_manage_links(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    player = await create_user(db_session, hasher, email="p@example.com")
    headers = bearer((await login(client, player.email))["access_token"])

    forbidden = await client.post(_LINKS, json={"kind": "player_static"}, headers=headers)
    anonymous = await client.get(_LINKS)

    assert forbidden.status_code == HTTPStatus.FORBIDDEN
    assert anonymous.status_code == HTTPStatus.UNAUTHORIZED


async def test__share_links_api__coach_cannot_list_or_deactivate_the_trainers_links(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    trainer = await create_trainer(db_session, hasher)
    coach, _ = await create_coach(db_session, hasher, trainer)
    link = await create_share_link(db_session, trainer)
    headers = bearer((await login(client, coach.email))["access_token"])

    listed = await client.get(_LINKS, headers=headers)
    deleted = await client.delete(f"{_LINKS}/{link.id}", headers=headers)

    async def is_active(session: AsyncSession) -> bool:
        return (await session.execute(select(ShareLink.is_active))).scalar_one()

    assert [(r.status_code, r.json()["error_code"]) for r in (listed, deleted)] == [
        (HTTPStatus.FORBIDDEN, ErrorCode.FORBIDDEN)
    ] * 2
    assert await read(db_session, is_active) is True


async def test__public_preview__is_rate_limited_per_ip(client: AsyncClient) -> None:
    # "!" is outside the code alphabet, so no request reaches the database.
    responses = [await client.get(f"{_PUBLIC}/!") for _ in range(_PUBLIC_LIMIT_PER_MINUTE + 1)]

    assert [r.status_code for r in responses] == [HTTPStatus.NOT_FOUND] * (
        _PUBLIC_LIMIT_PER_MINUTE
    ) + [HTTPStatus.TOO_MANY_REQUESTS]
    assert responses[-1].json()["error_code"] == ErrorCode.RATE_LIMITED
    assert int(responses[-1].headers["Retry-After"]) > 0


async def test__public_preview__records_keyed_hashes_of_user_agent_and_ip(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, settings: Settings
) -> None:
    trainer = await create_trainer(db_session, hasher)
    link = await create_share_link(db_session, trainer)

    await client.get(f"{_PUBLIC}/{link.code}", headers={"User-Agent": _USER_AGENT})

    async def hashes(session: AsyncSession) -> list[tuple[str | None, str | None]]:
        rows = await session.execute(select(ShareLinkEvent.ua_hash, ShareLinkEvent.ip_hash))
        return [(row.ua_hash, row.ip_hash) for row in rows]

    salt = settings.hash_salt.get_secret_value()
    assert await read(db_session, hashes) == [
        (hmac_hash(_USER_AGENT, salt), hmac_hash("127.0.0.1", salt))
    ]


async def test__public_preview__returns_the_storage_url_of_the_trainer_logo(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    trainer = await create_trainer(db_session, hasher)
    link = await create_share_link(db_session, trainer)
    async with db_session.begin():
        await db_session.execute(update(TrainerProfile).values(logo_key="logos/acme.png"))

    response = await client.get(f"{_PUBLIC}/{link.code}")

    assert response.json()["logo_url"] == "https://cdn.test/logos/acme.png"
