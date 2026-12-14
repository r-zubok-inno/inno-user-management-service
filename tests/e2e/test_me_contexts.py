from http import HTTPStatus

from httpx import AsyncClient
from pytest import mark
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.security import PasswordHasher
from src.models.enums import LinkStatus
from tests.e2e.conftest import bearer, login
from tests.fakes.clock import FrozenClock
from tests.helpers import (
    at,
    create_coach,
    create_player_profile,
    create_trainer,
    create_user,
    link_player,
)

pytestmark = mark.integration

_CONTEXTS = "/api/v1/me/contexts"


async def test__contexts__lists_one_entry_per_active_link_with_current_flag(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, clock: FrozenClock
) -> None:
    first = await create_trainer(
        db_session, hasher, email="t1@example.com", slug="first", business_name="First Club"
    )
    second = await create_trainer(
        db_session, hasher, email="t2@example.com", slug="second", business_name="Second Club"
    )
    dropped = await create_trainer(db_session, hasher, email="t3@example.com", slug="dropped")
    parent = await create_user(db_session, hasher, email="parent@example.com")
    own = await create_player_profile(db_session, parent)
    kid = await create_player_profile(db_session, parent, display_name="Kid", is_dependent=True)
    await link_player(db_session, first, own, linked_at=at(clock.now(), days=-2))
    await link_player(db_session, second, own, linked_at=at(clock.now(), days=-1))
    await link_player(db_session, second, kid, linked_at=at(clock.now(), days=-1))
    await link_player(db_session, dropped, own, status=LinkStatus.INACTIVE, linked_at=clock.now())
    tokens = await login(client, "parent@example.com")

    response = await client.get(_CONTEXTS, headers=bearer(tokens["access_token"]))

    assert response.status_code == HTTPStatus.OK
    assert response.json() == {
        "items": [
            {
                "trainer_id": str(second.id),
                "business_name": "Second Club",
                "slug": "second",
                "logo_url": None,
                "is_current": True,
                "linked_player_profile_ids": sorted([str(own.id), str(kid.id)]),
            },
            {
                "trainer_id": str(first.id),
                "business_name": "First Club",
                "slug": "first",
                "logo_url": None,
                "is_current": False,
                "linked_player_profile_ids": [str(own.id)],
            },
        ]
    }


async def test__contexts__coach_has_one_context_with_no_profile_ids(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    trainer = await create_trainer(db_session, hasher, business_name="Acme Tennis")
    coach, _ = await create_coach(db_session, hasher, trainer)
    tokens = await login(client, coach.email)

    response = await client.get(_CONTEXTS, headers=bearer(tokens["access_token"]))

    assert response.json()["items"] == [
        {
            "trainer_id": str(trainer.id),
            "business_name": "Acme Tennis",
            "slug": "acme",
            "logo_url": None,
            "is_current": True,
            "linked_player_profile_ids": [],
        }
    ]


async def test__contexts__trainer_is_forbidden(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    trainer = await create_trainer(db_session, hasher)
    tokens = await login(client, trainer.email)

    response = await client.get(_CONTEXTS, headers=bearer(tokens["access_token"]))

    assert response.status_code == HTTPStatus.FORBIDDEN
