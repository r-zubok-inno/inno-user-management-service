from http import HTTPMethod, HTTPStatus
from uuid import NAMESPACE_OID, UUID, uuid4, uuid5

from httpx import AsyncClient
from pytest import fixture, mark, param
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.security import PasswordHasher
from src.models.enums import LinkSource
from src.models.identity import User
from src.models.profiles import TrainerPlayerLink
from tests.conftest import STRONG_PASSWORD
from tests.e2e.conftest import bearer, login
from tests.fakes.clock import FrozenClock
from tests.fakes.rsvp import FakeRsvpGateway
from tests.helpers import (
    create_admin,
    create_player_profile,
    create_share_link,
    create_trainer,
    create_user,
    link_player,
)

pytestmark = mark.integration

_PLAYERS = "/api/v1/me/players"
_BODY = {"display_name": "Mia Doe", "birth_date": "2016-06-01", "gender": "female"}


@fixture
async def headers(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, clock: FrozenClock
) -> dict[str, str]:
    trainer = await create_trainer(db_session, hasher)
    parent = await create_user(db_session, hasher, email="parent@example.com")
    own = await create_player_profile(db_session, parent)
    await link_player(db_session, trainer, own, linked_at=clock.now())
    return bearer((await login(client, parent.email))["access_token"])


async def test__me_players__create_returns_profile_with_links_and_get_matches(
    client: AsyncClient, headers: dict[str, str]
) -> None:
    contexts = await client.get("/api/v1/me/contexts", headers=headers)
    trainer_id = contexts.json()["items"][0]["trainer_id"]

    created = await client.post(
        _PLAYERS, json=_BODY | {"trainer_ids": [trainer_id]}, headers=headers
    )
    fetched = await client.get(f"{_PLAYERS}/{created.json()['id']}", headers=headers)

    body = created.json()
    assert created.status_code == HTTPStatus.CREATED
    assert fetched.json() == body
    assert {
        key: body[key]
        for key in (
            "display_name",
            "birth_date",
            "gender",
            "is_dependent",
            "has_login",
            "token_spend_requires_approval",
        )
    } == {
        "display_name": "Mia Doe",
        "birth_date": "2016-06-01",
        "gender": "female",
        "is_dependent": True,
        "has_login": False,
        "token_spend_requires_approval": True,
    }
    assert [
        (link["trainer_id"], link["business_name"], link["status"]) for link in body["links"]
    ] == [(trainer_id, "Acme Tennis", "active")]


@mark.parametrize(
    ("payload", "field"),
    [
        ({"school": "a\u0000b"}, "school"),
        ({"emergency_contact": {"name": "a\u0000b", "phone": "1"}}, "emergency_contact.name"),
    ],
)
async def test__me_players__nul_character_returns_422_and_stores_nothing(
    payload: dict[str, object], field: str, client: AsyncClient, headers: dict[str, str]
) -> None:
    response = await client.post(_PLAYERS, json=_BODY | payload, headers=headers)
    listed = await client.get(_PLAYERS, headers=headers)

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert [detail["field"] for detail in response.json()["details"]] == [field]
    assert listed.json()["items"] == []


async def test__me_players__validation_and_conflict_errors(
    client: AsyncClient, headers: dict[str, str]
) -> None:
    too_old = await client.post(
        _PLAYERS, json=_BODY | {"birth_date": "1990-01-01"}, headers=headers
    )
    first = await client.post(_PLAYERS, json=_BODY, headers=headers)
    duplicate = await client.post(_PLAYERS, json=_BODY, headers=headers)
    allowed = await client.post(f"{_PLAYERS}?allow_duplicate=true", json=_BODY, headers=headers)
    unknown_field = await client.post(_PLAYERS, json=_BODY | {"role": "trainer"}, headers=headers)

    assert too_old.json()["error_code"] == "INVALID_AGE"
    assert first.status_code == HTTPStatus.CREATED
    assert duplicate.status_code == HTTPStatus.CONFLICT
    assert duplicate.json()["error_code"] == "DUPLICATE_PLAYER"
    assert allowed.status_code == HTTPStatus.CREATED
    assert unknown_field.status_code == HTTPStatus.UNPROCESSABLE_ENTITY


async def test__me_players__patch_rename_to_duplicate_needs_allow_duplicate(
    client: AsyncClient, headers: dict[str, str]
) -> None:
    await client.post(_PLAYERS, json=_BODY, headers=headers)
    other = await client.post(_PLAYERS, json=_BODY | {"display_name": "Leo Doe"}, headers=headers)
    url = f"{_PLAYERS}/{other.json()['id']}"

    blocked = await client.patch(url, json={"display_name": "Mia Doe"}, headers=headers)
    allowed = await client.patch(
        f"{url}?allow_duplicate=true", json={"display_name": "Mia Doe"}, headers=headers
    )

    assert blocked.status_code == HTTPStatus.CONFLICT
    assert blocked.json()["error_code"] == "DUPLICATE_PLAYER"
    assert allowed.status_code == HTTPStatus.OK
    assert allowed.json()["display_name"] == "Mia Doe"


@mark.parametrize(
    "field", ["display_name", "birth_date", "gender", "token_spend_requires_approval"]
)
async def test__me_players__patch_null_on_required_field_is_422_naming_field(
    client: AsyncClient, headers: dict[str, str], field: str
) -> None:
    created = await client.post(_PLAYERS, json=_BODY, headers=headers)
    url = f"{_PLAYERS}/{created.json()['id']}"

    response = await client.patch(url, json={field: None}, headers=headers)
    unchanged = await client.get(url, headers=headers)

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert response.json()["error_code"] == "VALIDATION_ERROR"
    assert [detail["field"] for detail in response.json()["details"]] == [field]
    assert unchanged.json() == created.json()


async def test__me_players__patch_null_clears_optional_fields_and_empty_patch_changes_nothing(
    client: AsyncClient, headers: dict[str, str]
) -> None:
    created = await client.post(
        _PLAYERS,
        json=_BODY
        | {
            "school": "Central School",
            "jersey_number": 7,
            "emergency_contact": {"name": "Ann Doe", "phone": "<PHONE_NUMBER>"},
        },
        headers=headers,
    )
    url = f"{_PLAYERS}/{created.json()['id']}"

    empty = await client.patch(url, json={}, headers=headers)
    cleared = await client.patch(
        url,
        json={"school": None, "jersey_number": None, "emergency_contact": None},
        headers=headers,
    )

    assert empty.status_code == HTTPStatus.OK
    assert empty.json() == created.json()
    assert cleared.json() == created.json() | {
        "school": None,
        "jersey_number": None,
        "emergency_contact": None,
    }


@mark.parametrize(
    argnames=("contact", "field"),
    argvalues=(
        param(
            {"name": "", "phone": "<PHONE_NUMBER>"},
            "emergency_contact.name",
            id="empty_name",
        ),
        param(
            {"name": "Ann Doe", "phone": "   "},
            "emergency_contact.phone",
            id="blank_phone",
        ),
        param(
            {"name": "Ann Doe", "phone": "<PHONE_NUMBER>", "relation": "aunt"},
            "emergency_contact.relation",
            id="unknown_key",
        ),
    ),
)
async def test__me_players__invalid_emergency_contact_is_422_and_stores_nothing(
    client: AsyncClient, headers: dict[str, str], contact: dict[str, str], field: str
) -> None:
    created = await client.post(_PLAYERS, json=_BODY, headers=headers)
    url = f"{_PLAYERS}/{created.json()['id']}"
    payload = {"emergency_contact": contact}
    new_body = _BODY | {"display_name": "Leo Doe"} | payload

    posted = await client.post(_PLAYERS, json=new_body, headers=headers)
    patched = await client.patch(url, json=payload, headers=headers)
    listed = await client.get(_PLAYERS, headers=headers)

    for response in (posted, patched):
        assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
        assert [detail["field"] for detail in response.json()["details"]] == [field]
    assert listed.json()["items"] == [created.json()]


async def test__me_players__patch_delete_and_pagination(
    client: AsyncClient, headers: dict[str, str]
) -> None:
    ids = []
    for name in ("A One", "B Two", "C Three"):
        created = await client.post(_PLAYERS, json=_BODY | {"display_name": name}, headers=headers)
        ids.append(created.json()["id"])

    patched = await client.patch(
        f"{_PLAYERS}/{ids[0]}", json={"token_spend_requires_approval": False}, headers=headers
    )
    null_required = await client.patch(
        f"{_PLAYERS}/{ids[0]}", json={"gender": None}, headers=headers
    )
    page = await client.get(f"{_PLAYERS}?limit=2", headers=headers)
    rest = await client.get(
        f"{_PLAYERS}?limit=2&cursor={page.json()['next_cursor']}", headers=headers
    )
    deleted = await client.delete(f"{_PLAYERS}/{ids[0]}", headers=headers)
    after = await client.get(f"{_PLAYERS}/{ids[0]}", headers=headers)

    assert patched.json()["token_spend_requires_approval"] is False
    assert null_required.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert null_required.json()["details"][0]["field"] == "gender"
    assert [item["id"] for item in page.json()["items"]] == ids[:2]
    assert [item["id"] for item in rest.json()["items"]] == ids[2:]
    assert rest.json()["next_cursor"] is None
    assert deleted.status_code == HTTPStatus.NO_CONTENT
    assert after.status_code == HTTPStatus.NOT_FOUND


async def test__me_players__bad_cursor_is_422_and_trainer_role_is_403(
    client: AsyncClient, headers: dict[str, str], db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    bad = await client.get(f"{_PLAYERS}?cursor=zzz", headers=headers)
    trainer = await create_trainer(db_session, hasher, email="t2@example.com", slug="t2")
    trainer_headers = bearer((await login(client, trainer.email))["access_token"])
    forbidden = await client.get(_PLAYERS, headers=trainer_headers)

    assert bad.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert forbidden.status_code == HTTPStatus.FORBIDDEN


@mark.parametrize(
    ("method", "payload"),
    [
        (HTTPMethod.GET, None),
        (HTTPMethod.PATCH, {"display_name": "Taken Over"}),
        (HTTPMethod.DELETE, None),
    ],
)
async def test__me_players__other_parents_dependent_is_404_and_untouched(
    client: AsyncClient,
    headers: dict[str, str],
    db_session: AsyncSession,
    hasher: PasswordHasher,
    method: HTTPMethod,
    payload: dict[str, str] | None,
) -> None:
    created = await client.post(_PLAYERS, json=_BODY, headers=headers)
    url = f"{_PLAYERS}/{created.json()['id']}"
    stranger = await create_user(db_session, hasher, email="stranger@example.com")
    stranger_headers = bearer((await login(client, stranger.email))["access_token"])

    response = await client.request(method, url, json=payload, headers=stranger_headers)
    listed = await client.get(_PLAYERS, headers=stranger_headers)
    unchanged = await client.get(url, headers=headers)

    assert response.status_code == HTTPStatus.NOT_FOUND
    assert response.json()["error_code"] == "NOT_FOUND"
    assert listed.json() == {"items": [], "next_cursor": None}
    assert unchanged.json() == created.json()


async def test__me_players__create_with_unlinked_trainer_is_404_and_creates_nothing(
    client: AsyncClient,
    headers: dict[str, str],
    db_session: AsyncSession,
    hasher: PasswordHasher,
) -> None:
    unlinked = await create_trainer(db_session, hasher, email="t2@example.com", slug="t2")
    contexts = await client.get("/api/v1/me/contexts", headers=headers)
    linked_id = contexts.json()["items"][0]["trainer_id"]

    responses = [
        await client.post(_PLAYERS, json=_BODY | {"trainer_ids": trainer_ids}, headers=headers)
        for trainer_ids in ([str(unlinked.id)], [linked_id, str(unlinked.id)], [str(uuid4())])
    ]
    listed = await client.get(_PLAYERS, headers=headers)

    assert [(r.status_code, r.json()["error_code"]) for r in responses] == [
        (HTTPStatus.NOT_FOUND, "NOT_FOUND")
    ] * 3
    assert listed.json()["items"] == []


@mark.parametrize(
    ("method", "path", "payload"),
    [
        (HTTPMethod.GET, _PLAYERS, None),
        (HTTPMethod.POST, _PLAYERS, _BODY),
        (HTTPMethod.GET, f"{_PLAYERS}/{UUID(int=0)}", None),
        (HTTPMethod.PATCH, f"{_PLAYERS}/{UUID(int=0)}", {}),
        (HTTPMethod.DELETE, f"{_PLAYERS}/{UUID(int=0)}", None),
        (HTTPMethod.POST, f"{_PLAYERS}/{UUID(int=0)}/trainers", {"trainer_id": str(UUID(int=0))}),
        (HTTPMethod.DELETE, f"{_PLAYERS}/{UUID(int=0)}/trainers/{UUID(int=0)}", None),
    ],
)
async def test__me_players__anonymous_request_is_401(
    client: AsyncClient, method: HTTPMethod, path: str, payload: dict[str, str] | None
) -> None:
    response = await client.request(method, path, json=payload)

    assert response.status_code == HTTPStatus.UNAUTHORIZED
    assert response.json()["error_code"] == "UNAUTHENTICATED"


async def test__me_players__child_login_cannot_create_or_delete(
    client: AsyncClient,
    headers: dict[str, str],
    db_session: AsyncSession,
    hasher: PasswordHasher,
) -> None:
    parent = await create_user(db_session, hasher, email="p2@example.com")
    child = await create_user(db_session, hasher, email="child@example.com")
    profile = await create_player_profile(db_session, parent, is_dependent=True, login_user=child)
    profile_id = str(profile.id)  # the 403 rollback expires ORM objects on the shared session
    child_headers = bearer((await login(client, child.email))["access_token"])
    parent_headers = bearer((await login(client, parent.email))["access_token"])

    created = await client.post(_PLAYERS, json=_BODY, headers=child_headers)
    deleted = await client.delete(f"{_PLAYERS}/{profile_id}", headers=child_headers)
    listed = await client.get(_PLAYERS, headers=parent_headers)

    assert [(r.status_code, r.json()["error_code"]) for r in (created, deleted)] == [
        (HTTPStatus.FORBIDDEN, "CHILD_FORBIDDEN")
    ] * 2
    assert [item["id"] for item in listed.json()["items"]] == [profile_id]


async def test__me_players__delete_with_paid_commitment_is_409_and_keeps_dependent(
    client: AsyncClient, headers: dict[str, str], rsvp: FakeRsvpGateway
) -> None:
    contexts = await client.get("/api/v1/me/contexts", headers=headers)
    trainer_id = contexts.json()["items"][0]["trainer_id"]
    created = await client.post(
        _PLAYERS, json=_BODY | {"trainer_ids": [trainer_id]}, headers=headers
    )
    player_id = created.json()["id"]
    url = f"{_PLAYERS}/{player_id}"
    rsvp.blocked.add((UUID(player_id), UUID(trainer_id)))

    response = await client.delete(url, headers=headers)
    unchanged = await client.get(url, headers=headers)

    assert response.status_code == HTTPStatus.CONFLICT
    assert response.json()["error_code"] == "ACTIVE_COMMITMENTS"
    assert response.json()["details"] == {
        "count": "1",
        "rsvp_ids": [str(uuid5(NAMESPACE_OID, f"{player_id}:{trainer_id}"))],
    }
    assert unchanged.json() == created.json()


async def test__me_players__trainer_link_add_returns_201_then_200_and_delete_returns_204(
    client: AsyncClient, headers: dict[str, str]
) -> None:
    contexts = await client.get("/api/v1/me/contexts", headers=headers)
    trainer_id = contexts.json()["items"][0]["trainer_id"]
    player_id = (await client.post(_PLAYERS, json=_BODY, headers=headers)).json()["id"]
    url = f"{_PLAYERS}/{player_id}/trainers"

    created = await client.post(url, json={"trainer_id": trainer_id}, headers=headers)
    existing = await client.post(url, json={"trainer_id": trainer_id}, headers=headers)
    removed = await client.delete(f"{url}/{trainer_id}", headers=headers)
    removed_again = await client.delete(f"{url}/{trainer_id}", headers=headers)

    assert [created.status_code, existing.status_code] == [
        HTTPStatus.CREATED,
        HTTPStatus.OK,
    ]
    assert created.json() == existing.json()
    assert created.json()["business_name"] == "Acme Tennis"
    assert removed.status_code == HTTPStatus.NO_CONTENT
    assert removed_again.status_code == HTTPStatus.NOT_FOUND


@mark.parametrize(
    ("method", "suffix", "payload"),
    [
        (HTTPMethod.POST, "trainers", {"trainer_id": str(UUID(int=0))}),
        (HTTPMethod.DELETE, f"trainers/{UUID(int=0)}", None),
    ],
)
async def test__me_players__child_login_cannot_change_trainer_links(
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    method: HTTPMethod,
    suffix: str,
    payload: dict[str, str] | None,
) -> None:
    parent = await create_user(db_session, hasher, email="p2@example.com")
    child = await create_user(db_session, hasher, email="child@example.com")
    profile = await create_player_profile(db_session, parent, is_dependent=True, login_user=child)
    url = f"{_PLAYERS}/{profile.id}/{suffix}"
    child_headers = bearer((await login(client, child.email))["access_token"])

    response = await client.request(method, url, json=payload, headers=child_headers)

    assert response.status_code == HTTPStatus.FORBIDDEN
    assert response.json()["error_code"] == "CHILD_FORBIDDEN"


@mark.parametrize(
    ("method", "has_trainer_suffix"),
    [(HTTPMethod.POST, False), (HTTPMethod.DELETE, True)],
)
async def test__me_players__other_parents_trainer_links_are_404_and_untouched(
    client: AsyncClient,
    headers: dict[str, str],
    db_session: AsyncSession,
    hasher: PasswordHasher,
    clock: FrozenClock,
    method: HTTPMethod,
    has_trainer_suffix: bool,
) -> None:
    contexts = await client.get("/api/v1/me/contexts", headers=headers)
    trainer_id = contexts.json()["items"][0]["trainer_id"]
    created = await client.post(
        _PLAYERS, json=_BODY | {"trainer_ids": [trainer_id]}, headers=headers
    )
    player_url = f"{_PLAYERS}/{created.json()['id']}"
    stranger = await create_user(db_session, hasher, email="stranger@example.com")
    stranger_profile = await create_player_profile(db_session, stranger)
    # Same trainer on purpose: otherwise the trainer check, not ownership, returns the 404.
    async with db_session.begin():
        trainer = await db_session.get_one(User, UUID(trainer_id))
    await link_player(db_session, trainer, stranger_profile, linked_at=clock.now())
    stranger_headers = bearer((await login(client, "stranger@example.com"))["access_token"])
    url = f"{player_url}/trainers"
    payload: dict[str, str] | None = {"trainer_id": trainer_id}
    if has_trainer_suffix:
        url, payload = f"{url}/{trainer_id}", None

    response = await client.request(method, url, json=payload, headers=stranger_headers)
    unchanged = await client.get(player_url, headers=headers)

    assert response.status_code == HTTPStatus.NOT_FOUND
    assert response.json()["error_code"] == "NOT_FOUND"
    assert unchanged.json() == created.json()


async def test__me_players__child_login_lets_the_child_sign_in_and_blocks_child_actions(
    client: AsyncClient, headers: dict[str, str]
) -> None:
    contexts = await client.get("/api/v1/me/contexts", headers=headers)
    trainer_id = contexts.json()["items"][0]["trainer_id"]
    player = await client.post(
        _PLAYERS, json=_BODY | {"trainer_ids": [trainer_id]}, headers=headers
    )
    player_id = player.json()["id"]

    created = await client.post(
        f"{_PLAYERS}/{player_id}/login",
        json={"username": "mia.d", "password": STRONG_PASSWORD},
        headers=headers,
    )
    child = await login(client, "mia.d")
    child_headers = bearer(child["access_token"])
    child_create = await client.post(_PLAYERS, json=_BODY, headers=child_headers)
    me = await client.get("/api/v1/me", headers=child_headers)

    assert created.status_code == HTTPStatus.CREATED
    assert created.json() == {
        "player_profile_id": player_id,
        "user_id": me.json()["user"]["id"],
        "username": "mia.d",
    }
    assert child["trainer_id"] == trainer_id
    assert child_create.status_code == HTTPStatus.FORBIDDEN
    assert child_create.json()["error_code"] == "CHILD_FORBIDDEN"
    assert me.status_code == HTTPStatus.OK  # UserBrief must accept the synthetic *.invalid email


async def test__me_players__removing_the_dependent_ends_the_child_sessions(
    client: AsyncClient, headers: dict[str, str]
) -> None:
    player_id = (await client.post(_PLAYERS, json=_BODY, headers=headers)).json()["id"]
    await client.post(
        f"{_PLAYERS}/{player_id}/login",
        json={"username": "mia.d", "password": STRONG_PASSWORD},
        headers=headers,
    )
    child = await login(client, "mia.d")

    await client.delete(f"{_PLAYERS}/{player_id}", headers=headers)
    me = await client.get("/api/v1/me", headers=bearer(child["access_token"]))
    refreshed = await client.post(
        "/api/v1/auth/refresh", json={"refresh_token": child["refresh_token"]}
    )
    signed_in = await client.post(
        "/api/v1/auth/login", json={"identifier": "mia.d", "password": STRONG_PASSWORD}
    )

    assert [me.status_code, refreshed.status_code, signed_in.status_code] == [
        HTTPStatus.UNAUTHORIZED
    ] * 3


async def test__me_players__child_cannot_create_a_login(
    client: AsyncClient, headers: dict[str, str]
) -> None:
    player_id = (await client.post(_PLAYERS, json=_BODY, headers=headers)).json()["id"]
    await client.post(
        f"{_PLAYERS}/{player_id}/login",
        json={"username": "mia.d", "password": STRONG_PASSWORD},
        headers=headers,
    )
    child = await login(client, "mia.d")

    response = await client.post(
        f"{_PLAYERS}/{player_id}/login",
        json={"username": "mia.two", "password": STRONG_PASSWORD},
        headers=bearer(child["access_token"]),
    )

    assert response.status_code == HTTPStatus.FORBIDDEN
    assert response.json()["error_code"] == "CHILD_FORBIDDEN"


@mark.parametrize("username", ["ab", "Mia.D", "mia@example.com"])
async def test__me_players__child_login_rejects_an_unusable_username(
    username: str, client: AsyncClient, headers: dict[str, str]
) -> None:
    player_id = (await client.post(_PLAYERS, json=_BODY, headers=headers)).json()["id"]

    response = await client.post(
        f"{_PLAYERS}/{player_id}/login",
        json={"username": username, "password": STRONG_PASSWORD},
        headers=headers,
    )

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY


@mark.parametrize("source", [LinkSource.SHARE_LINK, LinkSource.ADMIN])
async def test__me_players__link_source_follows_the_parents_own_link(
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    clock: FrozenClock,
    source: LinkSource,
) -> None:
    trainer = await create_trainer(db_session, hasher)
    parent = await create_user(db_session, hasher, email="parent@example.com")
    own = await create_player_profile(db_session, parent)
    link = await link_player(db_session, trainer, own, linked_at=clock.now())
    if source is LinkSource.SHARE_LINK:
        share_link = await create_share_link(db_session, trainer)
        async with db_session.begin():
            link.source, link.share_link_id = source, share_link.id
            db_session.add(link)
    headers = bearer((await login(client, "parent@example.com"))["access_token"])
    body = {
        "display_name": "Sam",
        "birth_date": "2018-05-01",
        "gender": "female",
        "trainer_ids": [str(trainer.id)],
    }

    response = await client.post("/api/v1/me/players", json=body, headers=headers)
    dependent_url = f"{_PLAYERS}/{response.json()['id']}/trainers"
    await client.delete(f"{dependent_url}/{trainer.id}", headers=headers)
    async with db_session.begin():
        statement = select(TrainerPlayerLink).where(
            TrainerPlayerLink.player_profile_id == UUID(response.json()["id"])
        )
        ended = (await db_session.execute(statement)).scalar_one()
        ended.source = next(other for other in LinkSource if other is not source)  # stale
    reactivated = await client.post(
        dependent_url, json={"trainer_id": str(trainer.id)}, headers=headers
    )

    assert [item["source"] for item in response.json()["links"]] == [source.value]
    assert reactivated.json()["source"] == source.value


async def test__me_players__deactivated_trainer_is_hidden_until_reactivated(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, clock: FrozenClock
) -> None:
    admin = await create_admin(db_session, hasher)
    hidden = await create_trainer(db_session, hasher)
    visible = await create_trainer(db_session, hasher, email="o@example.com", slug="o")
    parent = await create_user(db_session, hasher, email="parent@example.com")
    kid = await create_player_profile(db_session, parent, display_name="Kid", is_dependent=True)
    for trainer in (hidden, visible):
        await link_player(db_session, trainer, kid, linked_at=clock.now())
    hidden_id, visible_id = str(hidden.id), str(visible.id)
    admin_headers = bearer((await login(client, admin.email))["access_token"])
    parent_headers = bearer((await login(client, parent.email))["access_token"])
    status_url = f"/api/v1/admin/users/{hidden_id}"

    await client.post(f"{status_url}/deactivate", json={}, headers=admin_headers)
    listed = await client.get("/api/v1/me/players", headers=parent_headers)
    single = await client.get(f"/api/v1/me/players/{kid.id}", headers=parent_headers)
    await client.post(f"{status_url}/reactivate", json={}, headers=admin_headers)
    restored = await client.get(f"/api/v1/me/players/{kid.id}", headers=parent_headers)

    assert [link["trainer_id"] for link in listed.json()["items"][0]["links"]] == [visible_id]
    assert [link["trainer_id"] for link in single.json()["links"]] == [visible_id]
    assert {link["trainer_id"] for link in restored.json()["links"]} == {hidden_id, visible_id}


async def test__me_players__add_already_linked_trainer_without_parent_link_returns_200(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, clock: FrozenClock
) -> None:
    trainer = await create_trainer(db_session, hasher)
    parent = await create_user(db_session, hasher, email="unlinked@example.com")
    child = await create_player_profile(db_session, parent, is_dependent=True)
    await link_player(db_session, trainer, child, linked_at=clock.now())
    path = f"{_PLAYERS}/{child.id}/trainers"
    body = {"trainer_id": str(trainer.id)}
    tokens = await login(client, "unlinked@example.com")

    response = await client.post(path, json=body, headers=bearer(tokens["access_token"]))

    assert response.status_code == HTTPStatus.OK
    assert response.json()["trainer_id"] == body["trainer_id"]
