from http import HTTPStatus
from uuid import UUID, uuid4

from httpx import AsyncClient
from pytest import mark
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.errors import ErrorCode
from src.core.security import PasswordHasher
from src.models.audit import AuditLog
from src.models.enums import LinkStatus
from src.models.profiles import TrainerPlayerLink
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

# (method, path) of every require_role(...) route that super_admin must not reach directly.
_ROLE_GATED_ROUTES = [
    ("GET", "/api/v1/me/contexts"),  # player, coach
    ("DELETE", f"/api/v1/trainer/players/{uuid4()}"),  # trainer
]


@mark.parametrize(("method", "path"), _ROLE_GATED_ROUTES)
async def test__r01__direct_super_admin_token_gets_403_on_role_gated_routes(
    method: str, path: str, client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    await create_admin(db_session, hasher)
    headers = bearer((await login(client, "admin@example.com"))["access_token"])

    response = await client.request(method, path, headers=headers)

    assert (response.status_code, response.json()["error_code"]) == (
        HTTPStatus.FORBIDDEN,
        ErrorCode.FORBIDDEN,
    )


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
