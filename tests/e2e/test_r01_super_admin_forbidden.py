from http import HTTPMethod, HTTPStatus
from uuid import UUID, uuid4

from httpx import AsyncClient
from pytest import mark
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.errors import ErrorCode
from src.core.security import PasswordHasher
from src.models.audit import AuditLog
from src.models.enums import LinkStatus
from src.models.identity import User
from src.models.profiles import PlayerProfile, TrainerPlayerLink
from tests.conftest import STRONG_PASSWORD
from tests.e2e.conftest import bearer, login
from tests.fakes.clock import FrozenClock
from tests.helpers import (
    create_admin,
    create_player_profile,
    create_trainer,
    create_user,
    link_player,
    read,
)

pytestmark = mark.integration

_PLAYERS = "/api/v1/me/players"
_NEW_PLAYER = {"display_name": "Mia Doe", "birth_date": "2016-06-01", "gender": "female"}
# (method, path, body) of require_role(...) routes that super_admin must not reach directly.
# Bodies are valid so that only the role check can reject the request.
_ROLE_GATED_ROUTES = [
    (HTTPMethod.GET, "/api/v1/me/contexts", None),  # player, coach
    (HTTPMethod.DELETE, f"/api/v1/trainer/players/{uuid4()}", None),  # trainer
    (HTTPMethod.GET, "/api/v1/trainer/share-links", None),  # trainer
    (HTTPMethod.POST, "/api/v1/trainer/share-links", {"kind": "player_static"}),  # trainer
    (HTTPMethod.DELETE, f"/api/v1/trainer/share-links/{uuid4()}", None),  # trainer
    (HTTPMethod.GET, _PLAYERS, None),  # player
    (HTTPMethod.POST, _PLAYERS, _NEW_PLAYER),  # player
    (HTTPMethod.GET, f"{_PLAYERS}/{uuid4()}", None),  # player
    (HTTPMethod.PATCH, f"{_PLAYERS}/{uuid4()}", {"display_name": "Leo Doe"}),  # player
    (HTTPMethod.DELETE, f"{_PLAYERS}/{uuid4()}", None),  # player
    (HTTPMethod.POST, f"{_PLAYERS}/{uuid4()}/trainers", {"trainer_id": str(uuid4())}),  # player
    (HTTPMethod.DELETE, f"{_PLAYERS}/{uuid4()}/trainers/{uuid4()}", None),  # player
    (
        HTTPMethod.POST,
        f"{_PLAYERS}/{uuid4()}/login",
        {"username": "mia.d", "password": STRONG_PASSWORD},
    ),  # player
    (HTTPMethod.GET, "/api/v1/me/coach-profile", None),  # coach
    (HTTPMethod.PATCH, "/api/v1/me/coach-profile", {"bio": "x"}),  # coach
    (HTTPMethod.GET, "/api/v1/trainer/coaches", None),  # trainer
    (HTTPMethod.POST, f"/api/v1/trainer/coaches/{uuid4()}/deactivate", None),  # trainer
]


@mark.parametrize(("method", "path", "payload"), _ROLE_GATED_ROUTES)
async def test__r01__direct_super_admin_token_gets_403_on_role_gated_routes(
    method: HTTPMethod,
    path: str,
    payload: dict[str, str] | None,
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
) -> None:
    await create_admin(db_session, hasher)
    headers = bearer((await login(client, "admin@example.com"))["access_token"])

    response = await client.request(method, path, json=payload, headers=headers)

    assert (response.status_code, response.json()["error_code"]) == (
        HTTPStatus.FORBIDDEN,
        ErrorCode.FORBIDDEN,
    )


async def test__r01__admin_creates_a_dependent_only_through_an_audited_impersonation(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    admin = await create_admin(db_session, hasher)
    parent = await create_user(db_session, hasher, email="parent@example.com")
    parent_id, admin_id = parent.id, admin.id
    admin_headers = bearer((await login(client, "admin@example.com"))["access_token"])
    started = (
        await client.post(
            f"/api/v1/admin/users/{parent_id}/impersonate",
            json={"reason": "support ticket"},
            headers=admin_headers,
        )
    ).json()

    response = await client.post(
        _PLAYERS, json=_NEW_PLAYER, headers=bearer(started["access_token"])
    )

    async def state(
        session: AsyncSession,
    ) -> tuple[
        list[tuple[UUID, UUID]], list[tuple[UUID | None, UUID | None, dict[str, str | None] | None]]
    ]:
        profiles = (await session.execute(select(PlayerProfile))).scalars()
        owned = [(profile.id, profile.owner_user_id) for profile in profiles]
        rows = (
            await session.execute(
                select(AuditLog).where(AuditLog.action == "impersonation.request")
            )
        ).scalars()
        audit = [(row.actor_user_id, row.act_user_id, row.metadata_) for row in rows]
        return owned, audit

    owned, audit = await read(db_session, state)
    assert response.status_code == HTTPStatus.CREATED
    assert response.headers["X-Impersonated-By"] == str(admin_id)
    assert owned == [(UUID(response.json()["id"]), parent_id)]
    assert audit == [(parent_id, admin_id, {"method": "POST", "path": _PLAYERS})]


async def test__r01__impersonating_admin_cannot_create_a_child_login(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    admin = await create_admin(db_session, hasher)
    parent = await create_user(db_session, hasher, email="parent@example.com")
    kid = await create_player_profile(db_session, parent, is_dependent=True)
    parent_id, admin_id, kid_id = parent.id, admin.id, kid.id
    admin_headers = bearer((await login(client, "admin@example.com"))["access_token"])
    started = (
        await client.post(
            f"/api/v1/admin/users/{parent_id}/impersonate",
            json={"reason": "support ticket"},
            headers=admin_headers,
        )
    ).json()

    response = await client.post(
        f"{_PLAYERS}/{kid_id}/login",
        json={"username": "mia.d", "password": STRONG_PASSWORD},
        headers=bearer(started["access_token"]),
    )

    async def state(
        session: AsyncSession,
    ) -> tuple[list[UUID | None], list[str | None], list[tuple[UUID | None, UUID | None]]]:
        logins = list((await session.execute(select(PlayerProfile.login_user_id))).scalars())
        children = list(
            (await session.execute(select(User.username).where(User.username == "mia.d"))).scalars()
        )
        rows = (
            await session.execute(
                select(AuditLog).where(AuditLog.action == "impersonation.request")
            )
        ).scalars()
        return logins, children, [(row.actor_user_id, row.act_user_id) for row in rows]

    logins, children, audit = await read(db_session, state)
    assert (response.status_code, response.json()["error_code"]) == (
        HTTPStatus.FORBIDDEN,
        ErrorCode.IMPERSONATION_FORBIDDEN,
    )
    assert logins == [None]
    assert children == []
    assert audit == [(parent_id, admin_id)]


async def test__r01__admin_acts_as_trainer_only_through_an_audited_impersonation(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, clock: FrozenClock
) -> None:
    admin = await create_admin(db_session, hasher)
    trainer = await create_trainer(db_session, hasher)
    parent = await create_user(db_session, hasher, email="parent@example.com")
    kid = await create_player_profile(db_session, parent, is_dependent=True)
    await link_player(db_session, trainer, kid, linked_at=clock.now())
    admin_headers = bearer((await login(client, "admin@example.com"))["access_token"])
    started = (
        await client.post(
            f"/api/v1/admin/users/{trainer.id}/impersonate",
            json={"reason": "erasure runbook"},
            headers=admin_headers,
        )
    ).json()

    kid_id, trainer_id, admin_id = kid.id, trainer.id, admin.id
    response = await client.delete(
        f"/api/v1/trainer/players/{kid_id}", headers=bearer(started["access_token"])
    )

    async def state(
        session: AsyncSession,
    ) -> tuple[list[LinkStatus], list[tuple[str, UUID | None, UUID | None]]]:
        links = list((await session.execute(select(TrainerPlayerLink.status))).scalars())
        rows = (await session.execute(select(AuditLog))).scalars()
        audit = [(row.action, row.actor_user_id, row.act_user_id) for row in rows]
        return links, audit

    links, audit = await read(db_session, state)
    assert response.status_code == HTTPStatus.NO_CONTENT
    assert links == [LinkStatus.INACTIVE]
    assert ("impersonation.request", trainer_id, admin_id) in audit
    assert ("trainer_link.ended", trainer_id, admin_id) in audit
