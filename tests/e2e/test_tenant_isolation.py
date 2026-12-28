"""Trainer A must not read or change trainer B's data: 404, never 403 (FR-012).

The public coach profile is cross-tenant on purpose and is not covered here.
"""

from dataclasses import dataclass
from http import HTTPMethod, HTTPStatus
from uuid import UUID

from httpx import AsyncClient
from pytest import MonkeyPatch, fixture, mark
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.config import Settings
from src.core.errors import ErrorCode
from src.core.security import PasswordHasher
from src.main import create_app
from src.models.audit import AuditLog
from src.models.enums import LinkStatus
from src.models.profiles import CoachProfile, ShareLink, TrainerPlayerLink
from tests.e2e.conftest import bearer, login
from tests.fakes.clock import FrozenClock
from tests.helpers import (
    app_routes,
    create_coach,
    create_player_profile,
    create_share_link,
    create_trainer,
    create_user,
    link_player,
    read,
)

pytestmark = mark.integration

_BASE = "/api/v1/trainer"
_EMAIL_A = "trainer-a@example.com"
_EMAIL_B = "trainer-b@example.com"
_FOREIGN_RESOURCE_CASES = (
    (HTTPMethod.GET, "/players/{player_id}/availability", HTTPStatus.OK),
    (HTTPMethod.DELETE, "/players/{player_id}", HTTPStatus.NO_CONTENT),
    (HTTPMethod.GET, "/coaches/{coach_id}/availability", HTTPStatus.OK),
    (HTTPMethod.POST, "/coaches/{coach_id}/deactivate", HTTPStatus.OK),
    (HTTPMethod.DELETE, "/share-links/{link_id}", HTTPStatus.NO_CONTENT),
)


@dataclass(frozen=True)
class Tenant:
    email: str
    player_id: UUID
    coach_id: UUID
    link_id: UUID


@fixture
async def tenants(
    db_session: AsyncSession, hasher: PasswordHasher, clock: FrozenClock
) -> tuple[Tenant, Tenant]:
    first = await _create_tenant(db_session, hasher, clock, email=_EMAIL_A, slug="a")
    second = await _create_tenant(db_session, hasher, clock, email=_EMAIL_B, slug="b")
    return first, second


@mark.parametrize(("method", "path_template", "owner_status"), _FOREIGN_RESOURCE_CASES)
async def test__tenant_isolation__foreign_resource_is_404_and_unchanged(
    client: AsyncClient,
    db_session: AsyncSession,
    tenants: tuple[Tenant, Tenant],
    method: HTTPMethod,
    path_template: str,
    owner_status: HTTPStatus,
) -> None:
    attacker, owner = tenants
    path = _BASE + path_template.format(
        player_id=owner.player_id, coach_id=owner.coach_id, link_id=owner.link_id
    )
    attacker_headers = bearer((await login(client, attacker.email))["access_token"])
    owner_headers = bearer((await login(client, owner.email))["access_token"])
    before = await _snapshot(db_session)

    foreign = await client.request(method, path, headers=attacker_headers)
    after = await _snapshot(db_session)
    # Positive control: the same request works for the owner, so the 404 is about tenancy.
    own = await client.request(method, path, headers=owner_headers)

    assert (foreign.status_code, foreign.json()["error_code"]) == (
        HTTPStatus.NOT_FOUND,
        ErrorCode.NOT_FOUND,
    )
    assert after == before
    assert own.status_code == owner_status, own.text


@mark.parametrize(("path", "id_field"), [("/coaches", "coach_id"), ("/share-links", "link_id")])
async def test__tenant_isolation__lists_contain_only_own_rows(
    client: AsyncClient, tenants: tuple[Tenant, Tenant], path: str, id_field: str
) -> None:
    own, _ = tenants
    headers = bearer((await login(client, own.email))["access_token"])

    response = await client.get(_BASE + path, headers=headers)

    assert response.status_code == HTTPStatus.OK, response.text
    assert [item["id"] for item in response.json()["items"]] == [str(getattr(own, id_field))]


def test__tenant_isolation__covers_every_trainer_route_with_an_id(
    settings: Settings, monkeypatch: MonkeyPatch
) -> None:
    production = settings.model_copy(update={"environment": "production"})
    monkeypatch.setattr("src.main.get_settings", lambda: production)
    routes = {
        (route.method, route.path.removeprefix(_BASE))
        for route in app_routes(create_app())
        if route.path.startswith(f"{_BASE}/") and "{" in route.path
    }

    assert routes == {(method, path) for method, path, _ in _FOREIGN_RESOURCE_CASES}


async def _create_tenant(
    session: AsyncSession, hasher: PasswordHasher, clock: FrozenClock, *, email: str, slug: str
) -> Tenant:
    trainer = await create_trainer(session, hasher, email=email, slug=slug)
    _, coach = await create_coach(session, hasher, trainer, email=f"coach-{slug}@example.com")
    parent = await create_user(session, hasher, email=f"parent-{slug}@example.com")
    player = await create_player_profile(session, parent, is_dependent=True)
    await link_player(session, trainer, player, linked_at=clock.now())
    link = await create_share_link(session, trainer)
    return Tenant(email=email, player_id=player.id, coach_id=coach.id, link_id=link.id)


async def _snapshot(
    session: AsyncSession,
) -> tuple[list[tuple[UUID, LinkStatus]], list[tuple[UUID, bool]], list[tuple[UUID, bool]], int]:
    """Everything a trainer write could touch, plus the audit row count."""

    async def query(
        inner: AsyncSession,
    ) -> tuple[
        list[tuple[UUID, LinkStatus]], list[tuple[UUID, bool]], list[tuple[UUID, bool]], int
    ]:
        links = await inner.execute(
            select(TrainerPlayerLink.id, TrainerPlayerLink.status).order_by(TrainerPlayerLink.id)
        )
        coaches = await inner.execute(
            select(CoachProfile.id, CoachProfile.is_active).order_by(CoachProfile.id)
        )
        share_links = await inner.execute(
            select(ShareLink.id, ShareLink.is_active).order_by(ShareLink.id)
        )
        audit_rows = await inner.scalar(select(func.count()).select_from(AuditLog))
        return (
            [(row.id, row.status) for row in links],
            [(row.id, row.is_active) for row in coaches],
            [(row.id, row.is_active) for row in share_links],
            audit_rows or 0,
        )

    return await read(session, query)
