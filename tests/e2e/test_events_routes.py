from dataclasses import dataclass, replace
from datetime import timedelta
from http import HTTPStatus

from httpx import AsyncClient
from pytest import mark, raises
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.errors import DomainError, ErrorCode
from src.core.ports import JobName
from src.core.security import PasswordHasher
from src.models.enums import LinkStatus, UserStatus
from src.models.identity import User
from src.models.profiles import TrainerPlayerLink
from src.services.events import NewEvent
from src.services.factory import ServiceBuilder, ServiceDeps
from tests.e2e.conftest import bearer, login
from tests.fakes.clock import FrozenClock
from tests.fakes.purchases import FakePurchaseGateway
from tests.fakes.queue import InMemoryJobQueue
from tests.helpers import (
    audit_rows,
    create_event,
    create_player_profile,
    create_trainer,
    create_user,
    link_player,
)

pytestmark = mark.integration


@dataclass(frozen=True)
class Family:
    trainer: User
    parent: dict[str, str]
    child: dict[str, str]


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
        {"starts_at": "2026-12-01T16:00:00+03:00"},
    ],
    ids=["empty_span", "both_prices", "no_price", "unknown_zone", "naive_time", "past_start"],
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


async def test__rsvp__child_request_waits_for_the_parent_and_is_idempotent(
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    clock: FrozenClock,
    purchases: FakePurchaseGateway,
    job_queue: InMemoryJobQueue,
) -> None:
    family = await _family(client, db_session, hasher, clock)
    url = await _rsvp_url(db_session, family, clock)

    first = await client.post(url, headers=family.child)
    second = await client.post(url, headers=family.child)

    assert first.status_code == HTTPStatus.ACCEPTED, first.text
    assert set(first.json()) == {"approval_id", "status", "expires_at"}
    assert first.json()["status"] == "pending"
    assert second.json()["approval_id"] == first.json()["approval_id"]
    assert purchases.calls == []
    assert [job.job for job in job_queue.sent] == [JobName.NOTIFY_PARENT_APPROVAL_REQUEST]


async def test__rsvp__child_token_spend_without_approval_books_at_once(
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    clock: FrozenClock,
    purchases: FakePurchaseGateway,
) -> None:
    family = await _family(client, db_session, hasher, clock, token_approval=False)
    url = await _rsvp_url(db_session, family, clock, token_price=3)

    response = await client.post(url, headers=family.child)

    assert response.status_code == HTTPStatus.CREATED, response.text
    assert response.json()["status"] == "confirmed"
    assert len(purchases.calls) == 1


@mark.parametrize(
    ("verified", "status", "charges"),
    [(True, HTTPStatus.CREATED, 1), (False, HTTPStatus.FORBIDDEN, 0)],
)
async def test__rsvp__adult_books_only_with_a_verified_email(
    verified: bool,
    status: HTTPStatus,
    charges: int,
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    clock: FrozenClock,
    purchases: FakePurchaseGateway,
) -> None:
    family = await _family(client, db_session, hasher, clock, parent_verified=verified)
    url = await _rsvp_url(db_session, family, clock)

    response = await client.post(url, headers=family.parent)

    assert response.status_code == status, response.text
    assert len(purchases.calls) == charges
    if not verified:
        assert response.json()["error_code"] == "EMAIL_NOT_VERIFIED"


@mark.parametrize(
    ("own_trainer", "starts_in", "status"),
    [(False, 1, HTTPStatus.NOT_FOUND), (True, -1, HTTPStatus.CONFLICT)],
    ids=["another_trainer", "started"],
)
async def test__rsvp__unavailable_event_is_refused(
    own_trainer: bool,
    starts_in: int,
    status: HTTPStatus,
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    clock: FrozenClock,
) -> None:
    family = await _family(client, db_session, hasher, clock)
    if not own_trainer:
        family = replace(
            family,
            trainer=await create_trainer(db_session, hasher, email="o@example.com", slug="other"),
        )
    url = await _rsvp_url(db_session, family, clock, starts_in=starts_in)

    response = await client.post(url, headers=family.parent)

    assert response.status_code == status, response.text


async def test__events__upcoming_are_ordered_by_start_across_pages(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, clock: FrozenClock
) -> None:
    family = await _family(client, db_session, hasher, clock)
    later = await create_event(db_session, family.trainer, starts_at=clock.now() + timedelta(2))
    sooner = await create_event(db_session, family.trainer, starts_at=clock.now() + timedelta(1))
    expected = [str(sooner.id), str(later.id)]

    first = (await client.get(_EVENTS, params={"limit": 1}, headers=family.parent)).json()
    second = (
        await client.get(
            _EVENTS, params={"limit": 1, "cursor": first["next_cursor"]}, headers=family.parent
        )
    ).json()

    assert [item["id"] for item in first["items"] + second["items"]] == expected


async def test__events__creation_is_audited(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    trainer = await create_trainer(db_session, hasher)
    trainer_id = trainer.id
    headers = bearer((await login(client, trainer.email))["access_token"])

    created = (await client.post(_TRAINER_EVENTS, json=_NEW, headers=headers)).json()
    rows = await audit_rows(db_session, "event.created")

    assert [(row.actor_user_id, str(row.target_id)) for row in rows] == [
        (trainer_id, created["id"])
    ]


async def test__rsvp__link_ended_before_the_charge_books_nothing(
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    clock: FrozenClock,
    purchases: FakePurchaseGateway,
) -> None:
    family = await _family(client, db_session, hasher, clock)
    url = await _rsvp_url(db_session, family, clock)
    async with db_session.begin():
        await db_session.execute(update(TrainerPlayerLink).values(status=LinkStatus.INACTIVE))

    response = await client.post(url, headers=family.parent)

    assert response.status_code == HTTPStatus.NOT_FOUND, response.text
    assert purchases.calls == []


async def test__events__a_deactivated_trainer_cannot_create(
    db_session: AsyncSession,
    hasher: PasswordHasher,
    service_deps: ServiceDeps,
    clock: FrozenClock,
) -> None:
    """The route guards answer first over HTTP; this covers a status change after them."""
    trainer = await create_trainer(db_session, hasher, status=UserStatus.INACTIVE)
    service = ServiceBuilder(
        session=db_session, queue=InMemoryJobQueue(), deps=service_deps
    ).events()
    starts_at = clock.now() + timedelta(days=1)
    new = NewEvent(
        title="Junior drills",
        starts_at=starts_at,
        ends_at=starts_at + timedelta(hours=1),
        timezone="UTC",
        price_cents=2500,
        token_price=None,
    )

    with raises(DomainError) as refused:
        await service.create(trainer.id, new)

    assert refused.value.code is ErrorCode.NOT_FOUND
    assert await audit_rows(db_session, "event.created") == []


async def _family(
    client: AsyncClient,
    session: AsyncSession,
    hasher: PasswordHasher,
    clock: FrozenClock,
    *,
    parent_verified: bool = True,
    token_approval: bool = True,
) -> Family:
    """A parent with an own profile and a child login, both linked to one trainer."""
    trainer = await create_trainer(session, hasher)
    parent = await create_user(
        session, hasher, email="parent@example.com", email_verified=parent_verified
    )
    child = await create_user(session, hasher, email="child@example.com")
    own = await create_player_profile(session, parent)
    kid = await create_player_profile(
        session, parent, display_name="Kid", is_dependent=True, login_user=child
    )
    if not token_approval:
        async with session.begin():
            kid.token_spend_requires_approval = False
    await link_player(session, trainer, own, linked_at=clock.now())
    await link_player(session, trainer, kid, linked_at=clock.now())
    parent_tokens = await login(client, "parent@example.com")
    child_tokens = await login(client, "child@example.com")
    return Family(
        trainer, bearer(parent_tokens["access_token"]), bearer(child_tokens["access_token"])
    )


async def _rsvp_url(
    session: AsyncSession,
    family: Family,
    clock: FrozenClock,
    *,
    starts_in: int = 1,
    token_price: int | None = None,
) -> str:
    event = await create_event(
        session,
        family.trainer,
        starts_at=clock.now() + timedelta(days=starts_in),
        token_price=token_price,
    )
    return f"{_EVENTS}/{event.id}/rsvp"
