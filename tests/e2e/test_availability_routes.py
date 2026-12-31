from datetime import timedelta
from http import HTTPStatus
from uuid import uuid4

from httpx import AsyncClient
from pytest import mark
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.security import PasswordHasher
from tests.e2e.conftest import bearer, login
from tests.fakes.clock import FrozenClock
from tests.helpers import (
    create_admin,
    create_coach,
    create_player_profile,
    create_trainer,
    create_user,
    link_player,
)

pytestmark = mark.integration

_ME = "/api/v1/me/availability"
_WINDOW = {"weekday": 1, "start_time": "09:00", "end_time": "11:00"}


async def _headers(client: AsyncClient, email: str) -> dict[str, str]:
    return bearer((await login(client, email))["access_token"])


async def test__me_availability__put_replaces_week_and_get_returns_it(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    player = await create_user(db_session, hasher, email="p@example.com")
    await create_player_profile(db_session, player)
    headers = await _headers(client, player.email)

    put = await client.put(
        _ME,
        json={"windows": [_WINDOW, _WINDOW | {"start_time": "11:00", "end_time": "12:30"}]},
        headers=headers,
    )
    got = await client.get(_ME, headers=headers)
    cleared = await client.put(_ME, json={"windows": []}, headers=headers)

    assert put.status_code == HTTPStatus.OK
    assert got.json() == put.json()
    assert [(w["start_time"], w["end_time"], w["is_available"]) for w in got.json()["windows"]] == [
        ("09:00:00", "11:00:00", True),
        ("11:00:00", "12:30:00", True),
    ]
    assert got.json()["timezone"] == "UTC"
    assert cleared.json()["windows"] == []


async def test__me_availability__overlap_and_inverted_times_are_422(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    player = await create_user(db_session, hasher, email="p@example.com")
    await create_player_profile(db_session, player)
    headers = await _headers(client, player.email)

    overlap = await client.put(
        _ME,
        json={"windows": [_WINDOW, _WINDOW | {"start_time": "10:00", "end_time": "12:00"}]},
        headers=headers,
    )
    inverted = await client.put(
        _ME,
        json={"windows": [_WINDOW | {"start_time": "12:00", "end_time": "11:00"}]},
        headers=headers,
    )
    bad_day = await client.put(_ME, json={"windows": [_WINDOW | {"weekday": 7}]}, headers=headers)

    assert overlap.json()["error_code"] == "OVERLAPPING_WINDOWS"
    assert inverted.json()["error_code"] == "VALIDATION_ERROR"
    assert bad_day.status_code == HTTPStatus.UNPROCESSABLE_ENTITY


async def test__availability__parent_sets_dependent_week_and_trainer_reads_it(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, clock: FrozenClock
) -> None:
    trainer = await create_trainer(db_session, hasher)
    other = await create_trainer(db_session, hasher, email="o@example.com", slug="o")
    parent = await create_user(db_session, hasher, email="parent@example.com")
    kid = await create_player_profile(db_session, parent, display_name="Kid", is_dependent=True)
    await link_player(db_session, trainer, kid, linked_at=clock.now())
    parent_headers = await _headers(client, parent.email)
    trainer_headers = await _headers(client, trainer.email)
    other_headers = await _headers(client, other.email)

    put = await client.put(
        f"/api/v1/me/players/{kid.id}/availability",
        json={"windows": [_WINDOW]},
        headers=parent_headers,
    )
    read_back = await client.get(
        f"/api/v1/me/players/{kid.id}/availability", headers=parent_headers
    )
    seen = await client.get(
        f"/api/v1/trainer/players/{kid.id}/availability", headers=trainer_headers
    )
    hidden = await client.get(
        f"/api/v1/trainer/players/{kid.id}/availability", headers=other_headers
    )

    assert put.status_code == read_back.status_code == seen.status_code == HTTPStatus.OK
    assert seen.json() == put.json()
    assert hidden.status_code == HTTPStatus.NOT_FOUND


async def test__availability__coach_my_times_and_trainer_view(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    trainer = await create_trainer(db_session, hasher)
    other = await create_trainer(db_session, hasher, email="o@example.com", slug="o")
    coach, coach_row = await create_coach(db_session, hasher, trainer)
    coach_headers = await _headers(client, coach.email)

    await client.put(_ME, json={"windows": [_WINDOW]}, headers=coach_headers)
    seen = await client.get(
        f"/api/v1/trainer/coaches/{coach_row.id}/availability",
        headers=await _headers(client, trainer.email),
    )
    hidden = await client.get(
        f"/api/v1/trainer/coaches/{coach_row.id}/availability",
        headers=await _headers(client, other.email),
    )

    assert len(seen.json()["windows"]) == 1
    assert hidden.status_code == HTTPStatus.NOT_FOUND


async def test__availability__routes_are_forbidden_to_the_wrong_role(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    trainer = await create_trainer(db_session, hasher)
    player = await create_user(db_session, hasher, email="p@example.com")

    trainer_on_me = await client.get(_ME, headers=await _headers(client, trainer.email))
    player_on_trainer = await client.get(
        "/api/v1/trainer/players/00000000-0000-7000-8000-000000000001/availability",
        headers=await _headers(client, player.email),
    )

    assert trainer_on_me.status_code == HTTPStatus.FORBIDDEN
    assert player_on_trainer.status_code == HTTPStatus.FORBIDDEN


@mark.parametrize(
    "start_time",
    ["09:00+02:00", "09:00Z", 32400],
)
async def test__me_availability__offset_times_are_422(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, start_time: str | int
) -> None:
    player = await create_user(db_session, hasher, email="p@example.com")
    await create_player_profile(db_session, player)
    headers = await _headers(client, player.email)

    response = await client.put(
        _ME, json={"windows": [_WINDOW | {"start_time": start_time}]}, headers=headers
    )

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert response.json()["error_code"] == "VALIDATION_ERROR"


async def test__availability__admin_reads_a_coach_week_and_nothing_else(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    trainer = await create_trainer(db_session, hasher)
    coach, _ = await create_coach(db_session, hasher, trainer)
    former, _ = await create_coach(
        db_session, hasher, trainer, email="former@example.com", is_active=False
    )
    player = await create_user(db_session, hasher, email="p@example.com")
    await create_player_profile(db_session, player)
    admin = await create_admin(db_session, hasher)
    # Read before any request: a 404 rolls the shared session back and expires the objects.
    coach_id, admin_email = coach.id, admin.email
    hidden_ids = [former.id, player.id, trainer.id]
    await client.put(_ME, json={"windows": [_WINDOW]}, headers=await _headers(client, coach.email))
    admin_headers = await _headers(client, admin_email)

    seen = await client.get(f"/api/v1/admin/users/{coach_id}/availability", headers=admin_headers)
    hidden = [
        await client.get(f"/api/v1/admin/users/{user_id}/availability", headers=admin_headers)
        for user_id in hidden_ids
    ]

    assert seen.status_code == HTTPStatus.OK
    assert len(seen.json()["windows"]) == 1
    assert [response.status_code for response in hidden] == [HTTPStatus.NOT_FOUND] * 3


async def test__availability__admin_route_refuses_impersonation_and_hides_from_bad_tokens(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    trainer = await create_trainer(db_session, hasher)
    admin = await create_admin(db_session, hasher)
    trainer_id = trainer.id
    url = f"/api/v1/admin/users/{trainer_id}/availability"
    started = await client.post(
        f"/api/v1/admin/users/{trainer_id}/impersonate",
        json={"reason": "ticket 4711"},
        headers=await _headers(client, admin.email),
    )

    impersonating = await client.get(url, headers=bearer(started.json()["access_token"]))
    bad_token = await client.get(url, headers=bearer("not-a-token"))

    assert [(r.status_code, r.json()["error_code"]) for r in (impersonating, bad_token)] == [
        (HTTPStatus.FORBIDDEN, "IMPERSONATION_FORBIDDEN"),
        (HTTPStatus.NOT_FOUND, "NOT_FOUND"),
    ]


@mark.parametrize("ending", ["exited", "expired"])
@mark.parametrize(
    "url",
    ["/api/v1/admin/users/{id}/availability", "/api/v1/trainer/coaches/{id}/availability"],
)
async def test__availability__hidden_route_reports_an_ended_impersonation(
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    clock: FrozenClock,
    url: str,
    ending: str,
) -> None:
    trainer = await create_trainer(db_session, hasher)
    admin = await create_admin(db_session, hasher)
    trainer_id = trainer.id
    started = await client.post(
        f"/api/v1/admin/users/{trainer_id}/impersonate",
        json={"reason": "ticket 4711"},
        headers=await _headers(client, admin.email),
    )
    impersonated = bearer(started.json()["access_token"])
    if ending == "exited":
        await client.post("/api/v1/auth/impersonation/exit", headers=impersonated)
    else:
        clock.advance(timedelta(minutes=60))

    response = await client.get(url.format(id=uuid4()), headers=impersonated)

    assert (response.status_code, response.json()["error_code"]) == (
        HTTPStatus.UNAUTHORIZED,
        "IMPERSONATION_EXPIRED",
    )


async def test__availability__admin_reads_a_suspended_coach_week(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    trainer = await create_trainer(db_session, hasher)
    coach, _ = await create_coach(db_session, hasher, trainer)
    admin = await create_admin(db_session, hasher)
    coach_id = coach.id
    admin_headers = await _headers(client, admin.email)
    deactivated = await client.post(
        f"/api/v1/admin/users/{coach_id}/deactivate", json={}, headers=admin_headers
    )

    seen = await client.get(f"/api/v1/admin/users/{coach_id}/availability", headers=admin_headers)

    assert deactivated.status_code == HTTPStatus.OK
    assert seen.status_code == HTTPStatus.OK
