from dataclasses import dataclass
from datetime import timedelta
from http import HTTPStatus
from uuid import UUID, uuid7

from httpx import AsyncClient
from pytest import fixture, mark
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.errors import ErrorCode
from src.core.security import PasswordHasher
from src.models.approvals import PurchaseApproval
from src.models.audit import AuditLog
from src.models.identity import User
from src.services.approvals import NewPurchase
from src.services.factory import ServiceBuilder
from tests.e2e.conftest import bearer, login
from tests.fakes.clock import FrozenClock
from tests.fakes.purchases import FakePurchaseGateway
from tests.helpers import (
    create_admin,
    create_player_profile,
    create_trainer,
    create_user,
    link_player,
    read,
)

pytestmark = mark.integration

_BASE = "/api/v1/me/approvals"


@dataclass(frozen=True)
class Pending:
    parent: User
    trainer_id: UUID
    approval_id: UUID


@fixture
async def pending(
    builder: ServiceBuilder,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    clock: FrozenClock,
) -> Pending:
    trainer = await create_trainer(db_session, hasher)
    parent = await create_user(db_session, hasher, email="parent@example.com", email_verified=True)
    child = await create_user(db_session, hasher, email="child@example.com")
    profile = await create_player_profile(db_session, parent, is_dependent=True, login_user=child)
    await link_player(db_session, trainer, profile, linked_at=clock.now())
    purchase = NewPurchase(
        trainer_id=trainer.id, subject_type="event", subject_id=uuid7(), amount_cents=2500
    )
    view = await builder.approvals().request(child.id, purchase)
    assert view is not None
    return Pending(parent, trainer.id, view.id)


async def test__approvals_list__shows_the_pending_row(
    client: AsyncClient, pending: Pending
) -> None:
    headers = bearer((await login(client, pending.parent.email))["access_token"])

    response = await client.get(_BASE, headers=headers)

    assert response.status_code == HTTPStatus.OK, response.text
    assert [(item["id"], item["status"]) for item in response.json()["items"]] == [
        (str(pending.approval_id), "pending")
    ]


async def test__approvals_list__hides_a_deactivated_trainers_pending_row_until_reactivation(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, pending: Pending
) -> None:
    expected_hidden_ids: list[str] = []
    expected_restored_ids = [str(pending.approval_id)]
    await create_admin(db_session, hasher)
    admin = bearer((await login(client, "admin@example.com"))["access_token"])
    parent = bearer((await login(client, pending.parent.email))["access_token"])
    trainer_url = f"/api/v1/admin/users/{pending.trainer_id}"

    deactivated = await client.post(f"{trainer_url}/deactivate", json={}, headers=admin)
    hidden = await client.get(_BASE, headers=parent)
    reactivated = await client.post(f"{trainer_url}/reactivate", json={}, headers=admin)
    restored = await client.get(_BASE, headers=parent)

    assert (deactivated.status_code, reactivated.status_code) == (HTTPStatus.OK, HTTPStatus.OK)
    assert [item["id"] for item in hidden.json()["items"]] == expected_hidden_ids
    assert [item["id"] for item in restored.json()["items"]] == expected_restored_ids


async def test__approvals_approve__replay_returns_the_identical_body(
    client: AsyncClient, pending: Pending
) -> None:
    headers = bearer((await login(client, pending.parent.email))["access_token"])
    headers |= {"Idempotency-Key": "k1"}
    url = f"{_BASE}/{pending.approval_id}/approve"

    first = await client.post(url, headers=headers)
    second = await client.post(url, headers=headers)

    assert (first.status_code, first.json()["status"]) == (HTTPStatus.OK, "approved")
    assert (second.status_code, second.json()) == (HTTPStatus.OK, first.json())


@mark.parametrize("action", ["approve", "deny"])
async def test__approvals_decision__requires_an_idempotency_key(
    client: AsyncClient, pending: Pending, action: str
) -> None:
    headers = bearer((await login(client, pending.parent.email))["access_token"])

    response = await client.post(
        f"{_BASE}/{pending.approval_id}/{action}", headers=headers, json={}
    )

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY, response.text
    assert response.json()["error_code"] == ErrorCode.VALIDATION_ERROR


async def test__approvals_deny__returns_the_denied_row_with_the_note(
    client: AsyncClient, pending: Pending
) -> None:
    headers = bearer((await login(client, pending.parent.email))["access_token"])
    headers |= {"Idempotency-Key": "k1"}

    response = await client.post(
        f"{_BASE}/{pending.approval_id}/deny", headers=headers, json={"parent_note": "Not now"}
    )

    assert response.status_code == HTTPStatus.OK, response.text
    assert (response.json()["status"], response.json()["parent_note"]) == ("denied", "Not now")


async def test__approvals_deny__rejects_an_overlong_note(
    client: AsyncClient, pending: Pending
) -> None:
    headers = bearer((await login(client, pending.parent.email))["access_token"])
    headers |= {"Idempotency-Key": "k1"}

    response = await client.post(
        f"{_BASE}/{pending.approval_id}/deny", headers=headers, json={"parent_note": "x" * 501}
    )

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY, response.text


@mark.parametrize("advance_first", [False, True])
async def test__approvals_approve__impersonator_is_audited(
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    clock: FrozenClock,
    pending: Pending,
    advance_first: bool,
) -> None:
    """R-01: the admin acting as the parent is recorded, also on the lazy expiry."""
    admin = await create_admin(db_session, hasher)
    if advance_first:
        clock.advance(timedelta(hours=48))
    admin_headers = bearer((await login(client, admin.email))["access_token"])
    impersonation = await client.post(
        f"/api/v1/admin/users/{pending.parent.id}/impersonate",
        headers=admin_headers,
        json={"reason": "support"},
    )
    headers = bearer(impersonation.json()["access_token"]) | {"Idempotency-Key": "k1"}

    response = await client.post(f"{_BASE}/{pending.approval_id}/approve", headers=headers)

    expected_status = HTTPStatus.CONFLICT if advance_first else HTTPStatus.OK
    assert response.status_code == expected_status, response.text
    statement = select(AuditLog.act_user_id).where(AuditLog.target_id == pending.approval_id)
    acting = await read(db_session, lambda s: s.scalars(statement))
    assert list(acting) == [admin.id]


async def test__approvals_approve__impersonated_unknown_outcome_is_audited(
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    clock: FrozenClock,
    pending: Pending,
    purchases: FakePurchaseGateway,
) -> None:
    expected_marked_at = clock.now()
    admin = await create_admin(db_session, hasher)
    expected_actors = [(pending.parent.id, admin.id)]
    admin_headers = bearer((await login(client, admin.email))["access_token"])
    impersonation = await client.post(
        f"/api/v1/admin/users/{pending.parent.id}/impersonate",
        headers=admin_headers,
        json={"reason": "support"},
    )
    headers = bearer(impersonation.json()["access_token"]) | {"Idempotency-Key": "k1"}
    purchases.error_after_call = ConnectionError("dropped")

    response = await client.post(f"{_BASE}/{pending.approval_id}/approve", headers=headers)

    assert response.status_code == HTTPStatus.BAD_GATEWAY, response.text
    assert response.json()["error_code"] == ErrorCode.NOT_AVAILABLE
    actors = select(AuditLog.actor_user_id, AuditLog.act_user_id).where(
        AuditLog.target_id == pending.approval_id,
        AuditLog.action == "approval.charge_unconfirmed",
    )
    rows = await read(db_session, lambda s: s.execute(actors))
    assert [tuple(row) for row in rows] == expected_actors
    marker = select(PurchaseApproval.charge_unconfirmed_at).where(
        PurchaseApproval.id == pending.approval_id
    )
    assert await read(db_session, lambda s: s.scalar(marker)) == expected_marked_at
