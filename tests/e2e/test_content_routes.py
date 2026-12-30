from http import HTTPStatus

from httpx import AsyncClient
from pytest import mark
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.security import PasswordHasher
from tests.e2e.conftest import bearer, login
from tests.fakes.clock import FrozenClock
from tests.helpers import (
    create_content,
    create_player_profile,
    create_trainer,
    create_user,
    link_player,
)

pytestmark = mark.integration


async def test__content__child_reads_only_the_content_of_their_own_trainer(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, clock: FrozenClock
) -> None:
    trainer = await create_trainer(db_session, hasher)
    other = await create_trainer(db_session, hasher, email="o@example.com", slug="o")
    parent = await create_user(db_session, hasher, email="parent@example.com")
    child = await create_user(db_session, hasher, email="child@example.com")
    kid = await create_player_profile(db_session, parent, is_dependent=True, login_user=child)
    await link_player(db_session, trainer, kid, linked_at=clock.now())
    mine = await create_content(db_session, trainer, title="Warm-up")
    await create_content(db_session, other, title="Not yours")
    headers = bearer((await login(client, "child@example.com"))["access_token"])

    response = await client.get("/api/v1/content", headers=headers)

    assert response.status_code == HTTPStatus.OK, response.text
    assert [(item["id"], item["title"]) for item in response.json()["items"]] == [
        (str(mine.id), "Warm-up")
    ]


async def test__content__pages_through_with_the_cursor(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, clock: FrozenClock
) -> None:
    trainer = await create_trainer(db_session, hasher)
    player = await create_user(db_session, hasher, email="player@example.com")
    profile = await create_player_profile(db_session, player)
    await link_player(db_session, trainer, profile, linked_at=clock.now())
    created_ids = [
        str((await create_content(db_session, trainer, title=title)).id)
        for title in ("First", "Second", "Third")
    ]
    headers = bearer((await login(client, "player@example.com"))["access_token"])

    first = await client.get("/api/v1/content", params={"limit": 2}, headers=headers)
    cursor = first.json()["next_cursor"]
    second = await client.get(
        "/api/v1/content", params={"limit": 2, "cursor": cursor}, headers=headers
    )

    assert [item["id"] for item in first.json()["items"]] == created_ids[:2]
    assert [item["id"] for item in second.json()["items"]] == created_ids[2:]
    assert second.json()["next_cursor"] is None
