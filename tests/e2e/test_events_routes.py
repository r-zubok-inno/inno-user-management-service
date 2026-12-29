from datetime import timedelta
from http import HTTPStatus

from httpx import AsyncClient
from pytest import mark
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.security import PasswordHasher
from tests.e2e.conftest import bearer, login
from tests.fakes.clock import FrozenClock
from tests.helpers import (
    create_event,
    create_player_profile,
    create_trainer,
    create_user,
    link_player,
)

pytestmark = mark.integration

_EVENTS = "/api/v1/events"
_TRAINER_EVENTS = "/api/v1/trainer/events"
_NEW = {
    "title": "Junior drills",
    "starts_at": "2026-12-20T16:00:00+03:00",
    "ends_at": "2026-12-20T17:00:00+03:00",
    "timezone": "Europe/Minsk",
    "price_cents": 2500,
}


async def test__events__trainer_creates_an_event(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    trainer = await create_trainer(db_session, hasher)
    trainer_id = str(trainer.id)
    headers = bearer((await login(client, trainer.email))["access_token"])

    response = await client.post(_TRAINER_EVENTS, json=_NEW, headers=headers)

    body = response.json()
    assert response.status_code == HTTPStatus.CREATED, response.text
    assert (body["trainer_id"], body["title"], body["price_cents"], body["token_price"]) == (
        trainer_id,
        "Junior drills",
        2500,
        None,
    )


@mark.parametrize(
    "change",
    [
        {"ends_at": _NEW["starts_at"]},
        {"token_price": 5},
        {"price_cents": None},
        {"timezone": "Mars/Olympus"},
        {"starts_at": "2026-12-20T16:00:00"},
    ],
    ids=["empty_span", "both_prices", "no_price", "unknown_zone", "naive_time"],
)
async def test__events__invalid_event_is_422(
    change: dict[str, str | int | None],
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
) -> None:
    trainer = await create_trainer(db_session, hasher)
    headers = bearer((await login(client, trainer.email))["access_token"])

    response = await client.post(_TRAINER_EVENTS, json=_NEW | change, headers=headers)

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY


async def test__events__child_sees_only_upcoming_events_of_the_linked_trainer(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, clock: FrozenClock
) -> None:
    trainer = await create_trainer(db_session, hasher)
    other = await create_trainer(db_session, hasher, email="o@example.com", slug="other")
    parent = await create_user(db_session, hasher, email="parent@example.com")
    child = await create_user(db_session, hasher, email="child@example.com")
    kid = await create_player_profile(db_session, parent, is_dependent=True, login_user=child)
    await link_player(db_session, trainer, kid, linked_at=clock.now())
    upcoming = await create_event(db_session, trainer, starts_at=clock.now() + timedelta(days=1))
    await create_event(db_session, trainer, starts_at=clock.now() - timedelta(days=1))
    await create_event(db_session, other, starts_at=clock.now() + timedelta(days=1))
    upcoming_id = str(upcoming.id)
    headers = bearer((await login(client, "child@example.com"))["access_token"])

    response = await client.get(_EVENTS, headers=headers)

    assert response.status_code == HTTPStatus.OK, response.text
    assert [item["id"] for item in response.json()["items"]] == [upcoming_id]
