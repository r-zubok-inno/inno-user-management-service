from http import HTTPStatus
from typing import cast
from uuid import UUID, uuid4

from httpx import AsyncClient
from pytest import mark
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.config import Settings
from src.core.errors import ErrorCode
from src.core.ports import JobName
from src.core.security import PasswordHasher, erasure_email_hash
from src.models.approvals import IdempotencyKey, PurchaseApproval
from src.models.audit import AuditLog
from src.models.commerce import PaymentMethod
from src.models.enums import ApprovalStatus, LinkStatus, Role, ShareLinkKind, UserStatus
from src.models.identity import (
    ImpersonationSession,
    Profile,
    RefreshToken,
    User,
    UserEmailHistory,
    UserErasure,
    UserStatusChange,
)
from src.models.profiles import (
    CoachProfile,
    PlayerProfile,
    ShareLink,
    TrainerPlayerLink,
    TrainerProfile,
)
from tests.conftest import STRONG_PASSWORD
from tests.e2e.conftest import bearer, login
from tests.fakes.clock import FrozenClock
from tests.fakes.queue import InMemoryJobQueue
from tests.helpers import (
    create_admin,
    create_approval,
    create_coach,
    create_player_profile,
    create_share_link,
    create_trainer,
    create_user,
    link_player,
    read,
    reveal_token,
    text_columns_containing,
)

pytestmark = mark.integration

_USERS = "/api/v1/admin/users"
_PARENT_EMAIL = "parent.secret@example.com"
_CHILD_LOGIN = "kid.login@example.com"
_FIRST_EMAIL = "first.address@example.com"
_SECOND_EMAIL = "second.address@example.com"


async def _admin(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> dict[str, str]:
    await create_admin(db_session, hasher)
    return bearer((await login(client, "admin@example.com"))["access_token"])


async def test__erase_parent__anonymises_cascades_to_dependents_and_leaves_no_plaintext_email(
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    settings: Settings,
    clock: FrozenClock,
    job_queue: InMemoryJobQueue,
) -> None:
    headers = await _admin(client, db_session, hasher)
    trainer = await create_trainer(db_session, hasher)
    parent = await create_user(db_session, hasher, email=_PARENT_EMAIL)
    child_login = await create_user(db_session, hasher, email=_CHILD_LOGIN)
    kid = await create_player_profile(
        db_session, parent, is_dependent=True, login_user=child_login, display_name="Kid Secret"
    )
    await link_player(db_session, trainer, kid, linked_at=clock.now())
    async with db_session.begin():
        db_session.add(PaymentMethod(user_id=parent.id, provider_token="pm_erasedparent01"))
    await create_share_link(
        db_session, trainer, kind=ShareLinkKind.COACH_UNIQUE, target_email=_PARENT_EMAIL
    )
    await login(client, _PARENT_EMAIL)
    # D-10: free text that names the person lives in mutable tables and must be scrubbed on erasure.
    await client.post(
        f"{_USERS}/{parent.id}/deactivate",
        json={"reason": f"complaint from {_PARENT_EMAIL}"},
        headers=headers,
    )
    await client.post(
        f"{_USERS}/{parent.id}/reactivate", json={"reason": "resolved"}, headers=headers
    )
    await client.post(
        f"{_USERS}/{parent.id}/impersonate",
        json={"reason": f"support for {_PARENT_EMAIL}"},
        headers=headers,
    )

    response = await client.request(
        "DELETE", f"{_USERS}/{parent.id}", json={"reason": "gdpr request 77"}, headers=headers
    )

    async def state(session: AsyncSession) -> dict[str, object]:
        users = {
            row.id: row
            for row in (
                await session.execute(select(User).where(User.id.in_([parent.id, child_login.id])))
            ).scalars()
        }
        ledger = list((await session.execute(select(UserErasure))).scalars())
        profile = await session.get(PlayerProfile, kid.id)
        link = (await session.execute(select(TrainerPlayerLink))).scalar_one()
        families = [
            row.revoked_at is not None
            for row in (
                await session.execute(select(RefreshToken).where(RefreshToken.user_id == parent.id))
            ).scalars()
        ]
        audit = list((await session.execute(select(AuditLog.action))).scalars())
        share_email = (await session.execute(select(ShareLink.target_email))).scalar_one()
        names = await session.get(Profile, parent.id)
        scrubbed_reasons = {
            "status": list((await session.execute(select(UserStatusChange.reason))).scalars()),
            "impersonation": list(
                (await session.execute(select(ImpersonationSession.reason))).scalars()
            ),
        }
        erased_audit_metadata = (
            await session.execute(
                select(AuditLog.metadata_).where(AuditLog.action == "user.erased")
            )
        ).scalar_one()
        return {
            "erased_audit_metadata": erased_audit_metadata,
            "scrubbed_reasons": scrubbed_reasons,
            "users": users,
            "ledger": ledger,
            "profile": profile,
            "link": link,
            "families": families,
            "audit": audit,
            "share_email": share_email,
            "names": names,
            "payment_methods": list((await session.execute(select(PaymentMethod))).scalars()),
        }

    data = await read(db_session, state)
    body = response.json()
    assert response.status_code == HTTPStatus.OK
    assert set(body) == {"user_id", "erased_at", "legal_retention_until", "erased_dependent_count"}
    assert body["erased_dependent_count"] == 1
    assert body["legal_retention_until"] == "2033-12-14"
    assert _PARENT_EMAIL not in response.text

    users = data["users"]
    assert isinstance(users, dict)
    for erased in (users[parent.id], users[child_login.id]):
        assert erased.status is UserStatus.DELETED
        assert erased.email == f"erased+{erased.id}@invalid"
        assert erased.deleted_at == clock.now()
    ledger = data["ledger"]
    assert isinstance(ledger, list)
    assert {row.original_user_id for row in ledger} == {parent.id, child_login.id}
    assert {row.original_email_hash for row in ledger} == {
        erasure_email_hash(_PARENT_EMAIL, settings.hash_salt.get_secret_value()),
        erasure_email_hash(_CHILD_LOGIN, settings.hash_salt.get_secret_value()),
    }
    assert data["scrubbed_reasons"] == {"status": [None, None], "impersonation": [None]}
    assert {row.reason for row in ledger} == {"gdpr request 77"}  # kept until the D-06 purge
    admin_id = await _admin_id(db_session)
    assert {row.erased_by for row in ledger} == {admin_id}
    assert (data["profile"].display_name, data["profile"].is_active) == ("Deleted Player", False)  # type: ignore[attr-defined]
    assert data["link"].status is LinkStatus.INACTIVE  # type: ignore[attr-defined]
    assert data["families"] == [True, True]  # login family + impersonation family
    assert "user.erased" in data["audit"]  # type: ignore[operator]
    erased_audit = data["erased_audit_metadata"]
    assert set(cast("dict[str, str]", erased_audit)) >= {"erasure_id", "reason_provided"}
    assert "gdpr request 77" not in str(erased_audit)  # D-10
    assert data["share_email"] == f"erased+{parent.id}@invalid"
    assert data["payment_methods"] == []
    assert (data["names"].first_name, data["names"].last_name) == ("Deleted", "User")  # type: ignore[attr-defined]

    for needle in (_PARENT_EMAIL, _CHILD_LOGIN, "Kid Secret"):
        assert (
            await text_columns_containing(db_session, needle) == []
        )  # FR-024 scan, reasons included
    purged = {
        item.kwargs["user_id"]
        for item in job_queue.sent
        if item.job is JobName.PURGE_ERASED_OBJECTS
    }
    assert purged == {str(parent.id), str(child_login.id)}


async def test__erase__second_call_is_already_erased_and_login_is_impossible(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    headers = await _admin(client, db_session, hasher)
    user = await create_user(db_session, hasher, email=_PARENT_EMAIL)

    first = await client.delete(f"{_USERS}/{user.id}?reason=gdpr", headers=headers)
    second = await client.delete(f"{_USERS}/{user.id}", headers=headers)
    relogin = await client.post(
        "/api/v1/auth/login",
        json={"identifier": _PARENT_EMAIL, "password": "correct-horse-battery-staple-91"},
    )

    assert first.status_code == HTTPStatus.OK
    assert (second.status_code, second.json()["error_code"]) == (
        HTTPStatus.CONFLICT,
        ErrorCode.ALREADY_ERASED,
    )
    assert relogin.status_code == HTTPStatus.UNAUTHORIZED


async def test__erase__unknown_404_self_and_super_admin_403(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    headers = await _admin(client, db_session, hasher)
    own_id = (await client.get("/api/v1/me", headers=headers)).json()["user"]["id"]
    other = await create_admin(db_session, hasher, email="admin2@example.com")
    other_id = other.id  # later commits expire ORM instances

    unknown = await client.delete(f"{_USERS}/{uuid4()}", headers=headers)
    self_erase = await client.delete(f"{_USERS}/{own_id}", headers=headers)
    admin_erase = await client.delete(f"{_USERS}/{other_id}", headers=headers)

    assert (unknown.status_code, self_erase.status_code, admin_erase.status_code) == (
        HTTPStatus.NOT_FOUND,
        HTTPStatus.FORBIDDEN,
        HTTPStatus.FORBIDDEN,
    )


async def test__erase_trainer__non_empty_tenant_is_409_with_counts_only(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, clock: FrozenClock
) -> None:
    headers = await _admin(client, db_session, hasher)
    trainer = await create_trainer(db_session, hasher)
    await create_coach(db_session, hasher, trainer)
    parent = await create_user(db_session, hasher, email="parent@example.com")
    kid = await create_player_profile(
        db_session, parent, is_dependent=True, display_name="Kid Name"
    )
    await link_player(db_session, trainer, kid, linked_at=clock.now())
    await create_share_link(db_session, trainer)
    trainer_id, kid_id = trainer.id, kid.id  # later commits expire ORM instances

    response = await client.delete(f"{_USERS}/{trainer_id}", headers=headers)

    assert (response.status_code, response.json()["error_code"]) == (
        HTTPStatus.CONFLICT,
        ErrorCode.TENANT_NOT_EMPTY,
    )
    assert response.json()["details"] == {
        "active_player_links": "1",
        "active_coaches": "1",
        "active_share_links": "1",
    }
    assert "Kid Name" not in response.text and str(kid_id) not in response.text


async def test__erase_trainer__succeeds_after_the_tenant_is_emptied_and_frees_the_slug(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, clock: FrozenClock
) -> None:
    headers = await _admin(client, db_session, hasher)
    trainer = await create_trainer(db_session, hasher)
    await create_coach(db_session, hasher, trainer)
    parent = await create_user(db_session, hasher, email="parent@example.com")
    kid = await create_player_profile(db_session, parent, is_dependent=True)
    await link_player(db_session, trainer, kid, linked_at=clock.now())
    share = await create_share_link(db_session, trainer)
    async with db_session.begin():
        await db_session.execute(update(TrainerPlayerLink).values(status=LinkStatus.INACTIVE))
        await db_session.execute(update(CoachProfile).values(is_active=False))
        await db_session.execute(
            update(ShareLink).where(ShareLink.id == share.id).values(is_active=False)
        )

    response = await client.delete(f"{_USERS}/{trainer.id}", headers=headers)

    async def slug(session: AsyncSession) -> TrainerProfile | None:
        return await session.get(TrainerProfile, trainer.id)

    stored = await read(db_session, slug)
    assert response.status_code == HTTPStatus.OK
    assert stored is not None
    assert (stored.business_name, stored.slug) == ("Deleted Trainer", f"deleted-{trainer.id.hex}")
    assert await text_columns_containing(db_session, "trainer@example.com") == []


async def test__erase__requires_admin_and_rejects_impersonated_principal(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    headers = await _admin(client, db_session, hasher)
    user = await create_user(db_session, hasher, email="p@example.com")
    started = (
        await client.post(
            f"{_USERS}/{user.id}/impersonate", json={"reason": "support ticket"}, headers=headers
        )
    ).json()

    response = await client.delete(f"{_USERS}/{user.id}", headers=bearer(started["access_token"]))

    assert response.json()["error_code"] == ErrorCode.IMPERSONATION_FORBIDDEN


async def test__erase__removes_earlier_addresses_from_invites_reasons_and_pending_changes(
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    settings: Settings,
    job_queue: InMemoryJobQueue,
) -> None:
    headers = await _admin(client, db_session, hasher)
    trainer = await create_trainer(db_session, hasher)
    user = await create_user(db_session, hasher, email=_FIRST_EMAIL)
    other = await create_user(db_session, hasher, email="other@example.com")
    earlier_erased = await create_user(db_session, hasher, email="gone@example.com")
    user_id, other_id, earlier_id = user.id, other.id, earlier_erased.id
    await create_share_link(
        db_session, trainer, kind=ShareLinkKind.COACH_UNIQUE, target_email=_FIRST_EMAIL
    )
    await _change_email(
        client, db_session, settings, job_queue, old=_FIRST_EMAIL, new=_SECOND_EMAIL
    )
    other_session = await login(client, "other@example.com")
    # Mixed case: the match must ignore it.
    await client.post(
        "/api/v1/me/email-change",
        json={"new_email": "First.Address@example.com", "current_password": STRONG_PASSWORD},
        headers=bearer(other_session["access_token"]),
    )
    await client.post(
        f"{_USERS}/{other_id}/deactivate",
        json={"reason": f"duplicate of {_FIRST_EMAIL}"},
        headers=headers,
    )
    await client.delete(f"{_USERS}/{earlier_id}?reason=asked by {_SECOND_EMAIL}", headers=headers)

    response = await client.delete(
        f"{_USERS}/{user_id}?reason=request from {_SECOND_EMAIL}, was {_FIRST_EMAIL}.",
        headers=headers,
    )

    reasons = await read(db_session, lambda s: s.scalars(select(UserErasure.reason)))
    assert response.status_code == HTTPStatus.OK, response.text
    assert sorted(map(str, reasons)) == [
        "asked by [erased email]",
        "request from [erased email], was [erased email].",
    ]
    for needle in (_FIRST_EMAIL, _SECOND_EMAIL):
        assert await text_columns_containing(db_session, needle) == []


async def test__erase__removes_the_address_of_a_redeemed_coach_invite_without_history(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    headers = await _admin(client, db_session, hasher)
    trainer = await create_trainer(db_session, hasher)
    coach = await create_user(db_session, hasher, email=_SECOND_EMAIL, role=Role.COACH)
    coach_id = coach.id
    link = await create_share_link(
        db_session, trainer, kind=ShareLinkKind.COACH_UNIQUE, target_email=_FIRST_EMAIL
    )
    async with db_session.begin():
        # An address changed before the history table existed.
        db_session.add(
            AuditLog(
                actor_user_id=coach_id,
                action="share_link.redeemed",
                target_type="share_link",
                target_id=link.id,
            )
        )

    response = await client.delete(f"{_USERS}/{coach_id}", headers=headers)

    assert response.status_code == HTTPStatus.OK, response.text
    assert await text_columns_containing(db_session, _FIRST_EMAIL) == []


async def test__erase__keeps_the_invite_of_an_account_that_now_holds_an_earlier_address(
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    settings: Settings,
    job_queue: InMemoryJobQueue,
) -> None:
    headers = await _admin(client, db_session, hasher)
    trainer = await create_trainer(db_session, hasher)
    user = await create_user(db_session, hasher, email=_FIRST_EMAIL)
    user_id = user.id
    await _change_email(
        client, db_session, settings, job_queue, old=_FIRST_EMAIL, new=_SECOND_EMAIL
    )
    await create_user(db_session, hasher, email=_FIRST_EMAIL)
    await create_share_link(
        db_session, trainer, kind=ShareLinkKind.COACH_UNIQUE, target_email=_FIRST_EMAIL
    )

    response = await client.delete(f"{_USERS}/{user_id}", headers=headers)

    targets = await read(db_session, lambda s: s.scalars(select(ShareLink.target_email)))
    assert response.status_code == HTTPStatus.OK, response.text
    assert list(targets) == [_FIRST_EMAIL]


@mark.parametrize("address", ["ΟΔΟΣ@example.com", "İpek@example.com"])
async def test__erase__removes_an_address_that_python_and_the_database_lower_differently(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, address: str
) -> None:
    headers = await _admin(client, db_session, hasher)
    trainer = await create_trainer(db_session, hasher)
    user = await create_user(db_session, hasher, email=address)
    other = await create_user(db_session, hasher, email="other@example.com")
    user_id, other_id = user.id, other.id
    await create_share_link(
        db_session, trainer, kind=ShareLinkKind.COACH_UNIQUE, target_email=address
    )
    other_session = await login(client, "other@example.com")
    await client.post(
        "/api/v1/me/email-change",
        json={"new_email": address, "current_password": STRONG_PASSWORD},
        headers=bearer(other_session["access_token"]),
    )
    await client.post(
        f"{_USERS}/{other_id}/deactivate",
        json={"reason": f"duplicate of {address}"},
        headers=headers,
    )

    response = await client.delete(f"{_USERS}/{user_id}", headers=headers)

    assert response.status_code == HTTPStatus.OK, response.text
    assert await text_columns_containing(db_session, address) == []


async def test__erase_parent__shared_address_invite_goes_to_its_current_holder(
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    clock: FrozenClock,
) -> None:
    headers = await _admin(client, db_session, hasher)
    trainer = await create_trainer(db_session, hasher)
    parent = await create_user(db_session, hasher, email=_PARENT_EMAIL)
    child_login = await create_user(db_session, hasher, email=_CHILD_LOGIN)
    parent_id = parent.id
    await create_player_profile(db_session, parent, is_dependent=True, login_user=child_login)
    await create_share_link(
        db_session, trainer, kind=ShareLinkKind.COACH_UNIQUE, target_email=_PARENT_EMAIL
    )
    async with db_session.begin():
        # The child replaced this address before the parent took it.
        db_session.add(
            UserEmailHistory(user_id=child_login.id, email=_PARENT_EMAIL, replaced_at=clock.now())
        )
    expected_targets = [f"erased+{parent_id}@invalid"]

    response = await client.delete(f"{_USERS}/{parent_id}", headers=headers)

    targets = await read(db_session, lambda s: s.scalars(select(ShareLink.target_email)))
    assert response.status_code == HTTPStatus.OK, response.text
    assert list(targets) == expected_targets


async def _admin_id(session: AsyncSession) -> UUID:
    async def query(inner: AsyncSession) -> UUID:
        statement = select(User.id).where(User.email == "admin@example.com")
        return (await inner.execute(statement)).scalar_one()

    return await read(session, query)


async def test__erase_coach__anonymises_every_coach_profile_and_leaves_no_personal_text(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    headers = await _admin(client, db_session, hasher)
    trainer = await create_trainer(db_session, hasher)
    other_trainer = await create_trainer(db_session, hasher, email="t2@example.com", slug="other")
    coach, current = await create_coach(db_session, hasher, trainer)
    coach_id = coach.id  # later commits expire ORM instances
    former = CoachProfile(user_id=coach_id, trainer_id=other_trainer.id, is_active=False)
    async with db_session.begin():
        db_session.add(former)
    async with db_session.begin():
        await db_session.execute(
            update(CoachProfile)
            .where(CoachProfile.user_id == coach_id)
            .values(
                bio="Secretbio of the coach",
                credentials="Secretcredential",
                certifications=[{"name": "Secretcertificate", "year": 2020}],
                is_public=True,
            )
        )

    response = await client.delete(f"{_USERS}/{coach_id}", headers=headers)

    async def profiles(session: AsyncSession) -> list[tuple[object, ...]]:
        rows = await session.execute(
            select(
                CoachProfile.bio,
                CoachProfile.credentials,
                CoachProfile.certifications,
                CoachProfile.is_public,
                CoachProfile.is_active,
            ).where(CoachProfile.user_id == coach_id)
        )
        return [tuple(row) for row in rows]

    assert response.status_code == HTTPStatus.OK
    assert await read(db_session, profiles) == [(None, None, [], False, False)] * 2
    for needle in ("Secretbio", "Secretcredential", "Secretcertificate"):
        assert await text_columns_containing(db_session, needle) == []


async def test__erase_parent__expires_approvals_and_drops_notes_and_idempotency_keys(
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    clock: FrozenClock,
) -> None:
    headers = await _admin(client, db_session, hasher)
    trainer = await create_trainer(db_session, hasher)
    parent = await create_user(db_session, hasher, email=_PARENT_EMAIL)
    kid = await create_player_profile(db_session, parent, is_dependent=True)
    for status in (ApprovalStatus.PENDING, ApprovalStatus.DENIED):
        await create_approval(
            db_session,
            trainer,
            kid,
            requested_at=clock.now(),
            status=status,
            parent_note="secret note",
        )
    async with db_session.begin():
        db_session.add(
            IdempotencyKey(principal_id=parent.id, key="k", endpoint="POST /a", request_hash="h")
        )

    response = await client.request("DELETE", f"{_USERS}/{parent.id}", json={}, headers=headers)

    assert response.status_code == HTTPStatus.OK, response.text
    rows = await read(
        db_session,
        lambda s: s.execute(select(PurchaseApproval.status, PurchaseApproval.parent_note)),
    )
    keys = await read(db_session, lambda s: s.scalars(select(IdempotencyKey.id)))
    assert sorted(rows.all()) == [
        (ApprovalStatus.DENIED, None),
        (ApprovalStatus.EXPIRED, None),
    ]
    assert list(keys) == []


async def test__erase_parent__expires_a_marked_approval_and_keeps_the_marker(
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    clock: FrozenClock,
) -> None:
    expected_marked_at = clock.now()
    headers = await _admin(client, db_session, hasher)
    trainer = await create_trainer(db_session, hasher)
    parent = await create_user(db_session, hasher, email=_PARENT_EMAIL)
    kid = await create_player_profile(db_session, parent, is_dependent=True)
    approval = await create_approval(db_session, trainer, kid, requested_at=clock.now())
    async with db_session.begin():
        approval.charge_unconfirmed_at = expected_marked_at
        db_session.add(approval)

    response = await client.request("DELETE", f"{_USERS}/{parent.id}", json={}, headers=headers)

    assert response.status_code == HTTPStatus.OK, response.text
    statement = select(PurchaseApproval.status, PurchaseApproval.charge_unconfirmed_at)
    rows = await read(db_session, lambda s: s.execute(statement))
    assert [tuple(row) for row in rows] == [(ApprovalStatus.EXPIRED, expected_marked_at)]


async def test__erase_child_login__scrubs_the_approvals_and_stored_responses_about_the_child(
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    clock: FrozenClock,
) -> None:
    expected_approvals = [(ApprovalStatus.DENIED, None), (ApprovalStatus.EXPIRED, None)]
    expected_keys = ["sibling"]
    headers = await _admin(client, db_session, hasher)
    trainer = await create_trainer(db_session, hasher)
    parent = await create_user(db_session, hasher, email=_PARENT_EMAIL)
    child_login = await create_user(db_session, hasher, email=_CHILD_LOGIN)
    kid = await create_player_profile(db_session, parent, is_dependent=True, login_user=child_login)
    sibling = await create_player_profile(
        db_session, parent, is_dependent=True, display_name="Sibling"
    )
    for status in (ApprovalStatus.PENDING, ApprovalStatus.DENIED):
        await create_approval(
            db_session,
            trainer,
            kid,
            requested_at=clock.now(),
            status=status,
            parent_note="secret note",
        )
    async with db_session.begin():
        db_session.add_all(
            IdempotencyKey(
                principal_id=parent.id,
                key=key,
                endpoint="POST /a",
                request_hash="h",
                response_body={"player_profile_id": str(profile.id), "parent_note": "note"},
            )
            for key, profile in (("kid", kid), ("sibling", sibling))
        )

    response = await client.delete(f"{_USERS}/{child_login.id}", headers=headers)

    assert response.status_code == HTTPStatus.OK, response.text
    statement = select(PurchaseApproval.status, PurchaseApproval.parent_note)
    rows = await read(db_session, lambda s: s.execute(statement))
    keys = await read(db_session, lambda s: s.scalars(select(IdempotencyKey.key)))
    assert sorted(tuple(row) for row in rows) == expected_approvals
    assert list(keys) == expected_keys


async def _change_email(
    client: AsyncClient,
    db_session: AsyncSession,
    settings: Settings,
    job_queue: InMemoryJobQueue,
    *,
    old: str,
    new: str,
) -> None:
    session = await login(client, old)
    await client.post(
        "/api/v1/me/email-change",
        json={"new_email": new, "current_password": STRONG_PASSWORD},
        headers=bearer(session["access_token"]),
    )
    token = await reveal_token(db_session, settings, job_queue, JobName.SEND_EMAIL_CHANGE)
    confirmed = await client.post("/api/v1/auth/email-change/confirm", json={"token": token})
    assert confirmed.status_code == HTTPStatus.NO_CONTENT, confirmed.text
