from http import HTTPStatus
from uuid import uuid4

from httpx import AsyncClient
from pytest import mark
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.errors import ErrorCode
from src.core.security import PasswordHasher
from src.models.audit import AuditLog
from src.models.enums import UserStatus
from src.models.identity import ImpersonationSession, RefreshToken, UserStatusChange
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

_USERS = "/api/v1/admin/users"
_REASON = "abuse report"


async def _admin(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> dict[str, str]:
    await create_admin(db_session, hasher)
    return bearer((await login(client, "admin@example.com"))["access_token"])


async def test__deactivate__sets_inactive_revokes_sessions_stores_reason_outside_audit(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    headers = await _admin(client, db_session, hasher)
    user = await create_user(db_session, hasher, email="p@example.com")
    user_tokens = await login(client, "p@example.com")

    response = await client.post(
        f"{_USERS}/{user.id}/deactivate", json={"reason": _REASON}, headers=headers
    )

    async def state(
        session: AsyncSession,
    ) -> tuple[list[bool], list[dict[str, str | None] | None], list[UserStatusChange]]:
        revoked = [
            row.revoked_at is not None
            for row in (
                await session.execute(select(RefreshToken).where(RefreshToken.user_id == user.id))
            ).scalars()
        ]
        audit = list(
            (
                await session.execute(
                    select(AuditLog.metadata_).where(AuditLog.action == "user.deactivated")
                )
            ).scalars()
        )
        changes = list((await session.execute(select(UserStatusChange))).scalars())
        return revoked, audit, changes

    revoked, audit, changes = await read(db_session, state)
    assert (response.status_code, response.json()["status"]) == (HTTPStatus.OK, "inactive")
    assert revoked == [True]
    assert len(changes) == 1
    (change,) = changes
    assert (change.user_id, change.from_status, change.to_status, change.reason) == (
        user.id,
        UserStatus.ACTIVE,
        UserStatus.INACTIVE,
        _REASON,
    )
    assert audit == [{"status_change_id": str(change.id), "reason_provided": "true"}]
    assert _REASON not in str(audit)  # D-10: free text never reaches append-only storage
    assert (
        await client.get("/api/v1/me", headers=bearer(user_tokens["access_token"]))
    ).status_code == HTTPStatus.UNAUTHORIZED
    relogin = await client.post(
        "/api/v1/auth/login",
        json={"identifier": "p@example.com", "password": "correct-horse-battery-staple-91"},
    )
    assert relogin.status_code == HTTPStatus.UNAUTHORIZED


async def test__deactivate_without_reason__audit_flag_is_false_and_reason_is_null(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    headers = await _admin(client, db_session, hasher)
    user = await create_user(db_session, hasher, email="p@example.com")

    await client.post(f"{_USERS}/{user.id}/deactivate", headers=headers)

    async def state(session: AsyncSession) -> tuple[str | None, dict[str, str | None] | None]:
        reason = (await session.execute(select(UserStatusChange.reason))).scalar_one()
        audit = (
            await session.execute(
                select(AuditLog.metadata_).where(AuditLog.action == "user.deactivated")
            )
        ).scalar_one()
        return reason, audit

    reason, audit = await read(db_session, state)
    assert reason is None
    assert audit is not None and audit["reason_provided"] == "false"


async def test__deactivate_then_reactivate__round_trip_and_invalid_transitions(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    headers = await _admin(client, db_session, hasher)
    user = await create_user(db_session, hasher, email="p@example.com")

    user_id = user.id
    reactivate_active = await client.post(f"{_USERS}/{user_id}/reactivate", headers=headers)
    first = await client.post(f"{_USERS}/{user_id}/deactivate", headers=headers)
    second = await client.post(f"{_USERS}/{user_id}/deactivate", headers=headers)
    back = await client.post(
        f"{_USERS}/{user_id}/reactivate", json={"reason": "appeal accepted"}, headers=headers
    )

    assert reactivate_active.json()["error_code"] == ErrorCode.INVALID_STATE_TRANSITION
    assert first.json()["status"] == "inactive"
    assert second.json()["error_code"] == ErrorCode.INVALID_STATE_TRANSITION
    assert back.json()["status"] == "active"


async def test__lifecycle_errors__follow_404_403_erased_409_order(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    headers = await _admin(client, db_session, hasher)
    admin_id = (await client.get("/api/v1/me", headers=headers)).json()["user"]["id"]
    other_admin = await create_admin(db_session, hasher, email="admin2@example.com")
    pending = await create_user(
        db_session, hasher, email="a@example.com", status=UserStatus.PENDING
    )
    gone = await create_user(db_session, hasher, email="b@example.com", status=UserStatus.DELETED)

    other_admin_id = other_admin.id
    pending_id = pending.id
    gone_id = gone.id
    results = {
        "unknown": await client.post(f"{_USERS}/{uuid4()}/deactivate", headers=headers),
        "pending_deactivate": await client.post(
            f"{_USERS}/{pending_id}/deactivate", headers=headers
        ),
        "pending_reactivate": await client.post(
            f"{_USERS}/{pending_id}/reactivate", headers=headers
        ),
        "deleted_deactivate": await client.post(f"{_USERS}/{gone_id}/deactivate", headers=headers),
        "deleted_reactivate": await client.post(f"{_USERS}/{gone_id}/reactivate", headers=headers),
        "self_deactivate": await client.post(f"{_USERS}/{admin_id}/deactivate", headers=headers),
        "self_reactivate": await client.post(f"{_USERS}/{admin_id}/reactivate", headers=headers),
        "admin_deactivate": await client.post(
            f"{_USERS}/{other_admin_id}/deactivate", headers=headers
        ),
    }

    assert {name: response.json()["error_code"] for name, response in results.items()} == {
        "unknown": ErrorCode.NOT_FOUND,
        "pending_deactivate": ErrorCode.INVALID_STATE_TRANSITION,
        "pending_reactivate": ErrorCode.INVALID_STATE_TRANSITION,
        "deleted_deactivate": ErrorCode.USER_ERASED,
        "deleted_reactivate": ErrorCode.USER_ERASED,
        "self_deactivate": ErrorCode.FORBIDDEN,
        "self_reactivate": ErrorCode.FORBIDDEN,
        "admin_deactivate": ErrorCode.FORBIDDEN,
    }


async def test__deactivate__non_admin_forbidden_and_impersonated_token_impersonation_forbidden(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    headers = await _admin(client, db_session, hasher)
    target = await create_user(db_session, hasher, email="t@example.com")
    await create_user(db_session, hasher, email="other@example.com")
    other_tokens = await login(client, "other@example.com")
    started = (
        await client.post(
            f"{_USERS}/{target.id}/impersonate", json={"reason": "support ticket"}, headers=headers
        )
    ).json()

    plain = await client.post(
        f"{_USERS}/{target.id}/deactivate", headers=bearer(other_tokens["access_token"])
    )
    impersonated = await client.post(
        f"{_USERS}/{target.id}/deactivate", headers=bearer(started["access_token"])
    )

    assert (plain.status_code, plain.json()["error_code"]) == (
        HTTPStatus.FORBIDDEN,
        ErrorCode.FORBIDDEN,
    )
    assert (impersonated.status_code, impersonated.json()["error_code"]) == (
        HTTPStatus.FORBIDDEN,
        ErrorCode.IMPERSONATION_FORBIDDEN,
    )


async def test__deactivate_trainer__tenant_users_lose_context_within_the_request(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, clock: FrozenClock
) -> None:
    headers = await _admin(client, db_session, hasher)
    trainer = await create_trainer(db_session, hasher)
    parent = await create_user(db_session, hasher, email="parent@example.com")
    own = await create_player_profile(db_session, parent)
    await link_player(db_session, trainer, own, linked_at=clock.now())
    parent_tokens = await login(client, "parent@example.com")
    parent_headers = bearer(parent_tokens["access_token"])
    warm = await client.get("/api/v1/me/contexts", headers=parent_headers)  # fills the cache

    await client.post(f"{_USERS}/{trainer.id}/deactivate", headers=headers)
    after = await client.get("/api/v1/me/contexts", headers=parent_headers)

    assert [item["trainer_id"] for item in warm.json()["items"]] == [str(trainer.id)]
    assert after.json()["items"] == []


async def test__deactivate__closes_open_impersonation_sessions_of_the_target(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    headers = await _admin(client, db_session, hasher)
    user = await create_user(db_session, hasher, email="p@example.com")
    await client.post(
        f"{_USERS}/{user.id}/impersonate", json={"reason": "support ticket"}, headers=headers
    )

    await client.post(f"{_USERS}/{user.id}/deactivate", headers=headers)

    async def end_reasons(session: AsyncSession) -> list[str | None]:
        rows = await session.execute(select(ImpersonationSession.end_reason))
        return list(rows.scalars())

    assert await read(db_session, end_reasons) == ["deactivated"]
