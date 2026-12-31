# Epic-01 Criteria 01.07#4, 01.08#2, 01.13#7 Implementation Plan

**Task:** TASK-001

> **For Claude:** Use `git-worktrees` to create isolated workspace, then implement with `coder` skill.

**Goal:** Close the three criteria: hidden routes keep `401 IMPERSONATION_EXPIRED`, coach invites stop matching by `casefold()`, and erasure removes current and earlier email addresses.

**Architecture:** `HiddenRoute` gets one shared set of disclosed codes that OpenAPI reuses. Invite matching moves to the database (`share_links.target_email` is CITEXT, the same identity rule as `users.email`). A new `user_email_history` table records replaced addresses, and `ErasureService` scrubs every known address from invites, pending email changes and admin reason columns.

**Tech Stack:** FastAPI, SQLAlchemy 2.x async, Alembic, PostgreSQL 16 (testcontainers, needs Docker), pytest, uv, ruff, mypy.

**Spec:** `/home/r_zubok/work/courses/python-accelerator/Task/Epics/Epic-01_User_Management_Authentication_SPEC.md` (US-01.07, US-01.08, US-01.13)

---

## Before you start

- Base the work on `origin/development`: `git fetch origin && git switch -c fix/epic-01-010708-113 origin/development`
- Run all commands from the repository (worktree) root. Baseline: `uv run pytest -q` must be green.
- Run the `/verify` skill immediately before each commit of production code.
- Every test must be run and seen failing before the implementation step.
- Commit messages end with `Co-Authored-By: Claude Sonnet 5.6 <noreply@anthropic.com>`.

## Decisions and known limits (read first)

| # | Decision |
|---|----------|
| D1 | Only `IMPERSONATION_FORBIDDEN` and `IMPERSONATION_EXPIRED` pass through a hidden route. Every other 401/403 stays 404. |
| D2 | Invite matching uses CITEXT equality in PostgreSQL, not Python `lower()`, so invites and `users.email` uniqueness cannot disagree. |
| D3 | Only addresses the user proved to own are scrubbed: the current one, confirmed replaced ones, and targets of coach invites they redeemed. Unconfirmed `new_email` values may be typos of a stranger's address and are not treated as the user's. |
| D4 | An earlier address now held by another account does not rewrite share links (it would break that person's invite). Reasons and pending changes are still scrubbed. |
| D5 | Reasons are redacted (`[erased email]`), not nulled, so the erasure justification survives. |

Limits to state in the PR description:

- Addresses replaced **before** migration 0011 were never stored. Only those that appear as a redeemed coach invite can be recovered. If production data with email changes already exists, this needs a manual answer from the DPO.
- An address typed into a reason **after** that person's erasure cannot be detected (only a salted hash remains).
- Other free text (`profiles`, content bodies, `parent_note` of other users) is not scanned.
- A pending email change to an erased address that is requested concurrently with the erasure can survive until the token purge.
- `user_email_history` is new personal data kept for the life of the account. The DPO should be informed (CFI policy: privacy obligations).

---

### Task 1: Hidden routes keep 401 IMPERSONATION_EXPIRED (01.07#4)

**Files:**
- Modify: `src/api/hidden.py`
- Modify: `src/api/openapi.py:51-105`
- Test: `tests/e2e/test_availability_routes.py`

**Step 1: Write the failing test**

Add `from datetime import timedelta`, `from uuid import uuid4`, `from pytest import mark` (already imported) to the imports of `tests/e2e/test_availability_routes.py`, then add after `test__availability__admin_route_refuses_impersonation_and_hides_from_bad_tokens`:

```python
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
```

The `client` fixture also fails any error code missing from OpenAPI, so this test covers `openapi.py`.

**Step 2: Run test to verify it fails**

Run: `uv run pytest tests/e2e/test_availability_routes.py -k ended_impersonation -v`
Expected: 4 FAILED, `(404, 'NOT_FOUND')` instead of `(401, 'IMPERSONATION_EXPIRED')`.

**Step 3: Write minimal implementation**

`src/api/hidden.py`: replace the module docstring, the constants and the condition.

```python
"""Routes whose existence is not disclosed (01.10#1).

Every refused caller gets 404, except an impersonated one: 403 on an admin route (01.07#7)
and 401 once the session has ended (01.07#4).
"""
```

```python
_REFUSALS = (HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN)
# Refusals that keep their own answer. OpenAPI documents the same set.
DISCLOSED_CODES = frozenset({ErrorCode.IMPERSONATION_FORBIDDEN, ErrorCode.IMPERSONATION_EXPIRED})
```

```python
                if exc.status in _REFUSALS and exc.code not in DISCLOSED_CODES:
```

`src/api/openapi.py`: add `from src.api.hidden import DISCLOSED_CODES` and change the filter in `_rewrite_errors`:

```python
        codes = {
            code
            for code in codes
            if ErrorCode(code) in DISCLOSED_CODES
            or status_for(ErrorCode(code)) not in (HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN)
        }
```

**Step 4: Run tests**

Run: `uv run pytest tests/e2e/test_availability_routes.py tests/unit/test_openapi_schema.py tests/e2e/test_permission_matrix.py tests/e2e/test_impersonation_routes.py -q`
Expected: PASS. The existing bad-token case must still return 404.

**Step 5: Commit**

```bash
git add src/api/hidden.py src/api/openapi.py tests/e2e/test_availability_routes.py
git commit -m "fix(impersonation): keep IMPERSONATION_EXPIRED on hidden routes (TASK-001 US-01.07)"
```

---

### Task 2: Coach invite email matching without casefold() (01.08#2)

`casefold()` maps `ß` to `ss`, so the owner of `straße@...` can redeem an invite sent to `strasse@...`.

**Files:**
- Modify: `src/repositories/share_links.py` (class `ShareLinkRepository`)
- Modify: `src/services/registration.py` (`redeem`, `_create_account`, `_require_target`)
- Test: `tests/integration/test_registration_service.py`

**Step 1: Write the failing tests**

Add after `test__redeem__coach_link_for_another_email_is_refused`:

```python
@mark.parametrize("path", ["register", "redeem"])
async def test__coach_link__does_not_match_an_address_that_only_casefolds_equal(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    trainer: User,
    hasher: PasswordHasher,
    clock: FrozenClock,
    path: str,
) -> None:
    lookalike = "straße@example.com"
    link = await create_share_link(
        db_session,
        trainer,
        kind=ShareLinkKind.COACH_UNIQUE,
        target_email="strasse@example.com",
        expires_at=clock.now() + timedelta(days=7),
    )
    service = builder.registration()

    with raises(DomainError) as raised:
        if path == "register":
            await service.register(link.code, _account(lookalike), make_ctx())
        else:
            coach = await create_user(
                db_session, hasher, email=lookalike, role=Role.COACH, email_verified=True
            )
            await _redeem(service, link, coach)

    assert raised.value.code is ErrorCode.LINK_EMAIL_MISMATCH
    assert await _rows(db_session, CoachProfile) == []
```

**Step 2: Run test to verify it fails**

Run: `uv run pytest tests/integration/test_registration_service.py -k casefolds -v`
Expected: 2 FAILED with `DID NOT RAISE`.

**Step 3: Write minimal implementation**

`src/repositories/share_links.py`: add `exists` to the `sqlalchemy` import and add the method:

```python
    async def is_addressed_to(self, link_id: UUID, email: str) -> bool:
        """`target_email` is CITEXT: the same identity rule as `users.email` uniqueness."""
        result = await self._session.execute(
            select(exists().where(ShareLink.id == link_id, ShareLink.target_email == email))
        )
        return bool(result.scalar_one())
```

`src/services/registration.py`: delete the module function `_require_target`, add this private method at the end of `RegistrationService`:

```python
    async def _require_target(self, link: ShareLink, email: str) -> None:
        if not await self._links.is_addressed_to(link.id, email):
            raise DomainError(
                ErrorCode.LINK_EMAIL_MISMATCH, "This invitation is for another email."
            )
```

Replace both call sites:

```python
                        await self._require_target(link, user.email)
```

```python
        if coach:
            await self._require_target(link, account.email)  # before the lookup: no account oracle
```

**Step 4: Run tests**

Run: `uv run pytest tests/integration/test_registration_service.py tests/e2e/test_register.py tests/e2e/test_coaches.py -q`
Expected: PASS, including the existing mixed-case signup (`New@Example.com`).

**Step 5: Commit**

```bash
git add src/repositories/share_links.py src/services/registration.py tests/integration/test_registration_service.py
git commit -m "fix(share-links): match coach invites by database email identity (TASK-001 US-01.08)"
```

---

### Task 3: Record replaced email addresses (01.13#7, part 1)

`EmailChangeService.confirm` is the only place that changes `users.email` outside erasure (admin PATCH has no email field).

**Files:**
- Modify: `src/models/identity.py`
- Create: `src/db/migrations/versions/0011_user_email_history.py`
- Modify: `src/repositories/users.py`
- Modify: `src/services/email_change.py:104`
- Test: `tests/e2e/test_email_change.py`
- Modify: `tests/integration/test_migrations.py:30` (`_EXPECTED_TABLES`)

**Step 1: Write the failing test**

In `tests/e2e/test_email_change.py` add `from sqlalchemy import text` and `read` to the `tests.helpers` import:

```python
async def test__email_change__confirm_records_the_replaced_address(
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    settings: Settings,
    job_queue: InMemoryJobQueue,
) -> None:
    await create_user(db_session, hasher, email="old@example.com")
    session = await login(client, "old@example.com")
    await client.post(
        "/api/v1/me/email-change",
        json={"new_email": "new@example.com", "current_password": STRONG_PASSWORD},
        headers=bearer(session["access_token"]),
    )
    token = await reveal_token(db_session, settings, job_queue, JobName.SEND_EMAIL_CHANGE)

    await client.post("/api/v1/auth/email-change/confirm", json={"token": token})

    rows = await read(
        db_session, lambda s: s.scalars(text("SELECT email FROM user_email_history"))
    )
    assert list(rows) == ["old@example.com"]
```

Also add `"user_email_history",` to `_EXPECTED_TABLES` in `tests/integration/test_migrations.py`.

**Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/e2e/test_email_change.py -k records tests/integration/test_migrations.py -v`
Expected: FAIL, `relation "user_email_history" does not exist`, and the expected-tables assertion fails.

**Step 3: Write minimal implementation**

`src/models/identity.py`, after `UserStatusChange`:

```python
class UserEmailHistory(Base):
    """Addresses a user replaced. Exists so erasure can find them (01.13#7); deleted by it."""

    __tablename__ = "user_email_history"
    __table_args__ = (Index("ix_user_email_history_user_id", "user_id"),)

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid7)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    email: Mapped[str] = mapped_column(CITEXT)
    replaced_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
```

`src/db/migrations/versions/0011_user_email_history.py`:

```python
"""replaced email addresses, so erasure can find them

Revision ID: 0011
Revises: 0010
"""

from os import environ
from re import fullmatch

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "user_email_history",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("email", postgresql.CITEXT(), nullable=False),
        sa.Column("replaced_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_user_email_history"),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name="fk_user_email_history_user_id_users",
            ondelete="RESTRICT",
        ),
    )
    op.create_index("ix_user_email_history_user_id", "user_email_history", ["user_id"])
    _grant_app_role()


def downgrade() -> None:
    op.drop_table("user_email_history")


def _grant_app_role() -> None:
    """Rows are written once and deleted by erasure, never updated."""
    role = environ.get("APP_DB_ROLE")
    if not role:
        return
    if fullmatch(r"[a-z_][a-z0-9_]{0,62}", role) is None:
        raise ValueError("APP_DB_ROLE must be a lower-case SQL identifier")
    quoted = op.get_bind().dialect.identifier_preparer.quote(role)
    op.execute(f"GRANT SELECT, INSERT, DELETE ON user_email_history TO {quoted}")
```

`src/repositories/users.py`: import `datetime` and `UserEmailHistory`, add to `UserRepository`:

```python
    def add_replaced_email(self, user_id: UUID, email: str, replaced_at: datetime) -> None:
        self._session.add(UserEmailHistory(user_id=user_id, email=email, replaced_at=replaced_at))
```

`src/services/email_change.py`, in `confirm`, directly before `user.email = ott.payload["new_email"]`:

```python
            self._users.add_replaced_email(user.id, user.email, now)
```

**Step 4: Run tests**

Run: `uv run pytest tests/e2e/test_email_change.py tests/integration/test_migrations.py tests/integration/test_email_change_service.py tests/integration/test_email_change_races.py -q`
Expected: PASS (includes ORM/migration parity and the downgrade/upgrade roundtrip). A confirm that fails with `EMAIL_TAKEN` rolls the history row back with the transaction.

**Step 5: Commit**

```bash
git add src/models/identity.py src/db/migrations/versions/0011_user_email_history.py src/repositories/users.py src/services/email_change.py tests/e2e/test_email_change.py tests/integration/test_migrations.py
git commit -m "feat(users): record replaced email addresses (TASK-001 US-01.13)"
```

---

### Task 4: Erasure removes every known address (01.13#7, part 2)

**Files:**
- Modify: `src/repositories/erasure.py`
- Modify: `src/services/erasure.py`
- Test: `tests/e2e/test_admin_erasure.py`

**Step 1: Write the failing tests**

In `tests/e2e/test_admin_erasure.py` add the constants below, add `reveal_token` to the `tests.helpers` import, add the tests, and put the helper at the bottom of the module.

```python
_FIRST_EMAIL = "first.address@example.com"
_SECOND_EMAIL = "second.address@example.com"
```

```python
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
    assert sorted(reasons) == [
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
```

```python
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
```

Add `from tests.conftest import STRONG_PASSWORD` to the imports. `Role` comes from `src.models.enums`.

**Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/e2e/test_admin_erasure.py -k "earlier or without_history" -v`
Expected: the first two tests FAIL (plain addresses in reasons, `share_links.target_email`, `one_time_tokens.payload`, `user_email_history.email`). The third (`keeps_the_invite`) passes already: it is a guard for D4.

**Step 3: Write the repository methods**

`src/repositories/erasure.py`: add `ShareLinkKind` to the enums import, `AuditLog` from `src.models.audit`, and `User`, `UserEmailHistory` to the identity import.

```python
    async def earlier_emails(self, user_id: UUID) -> list[str]:
        """Replaced addresses, plus targets of redeemed coach invites (changes before 0011)."""
        replaced = await self._session.execute(
            select(UserEmailHistory.email).where(UserEmailHistory.user_id == user_id)
        )
        invited = await self._session.execute(
            select(ShareLink.target_email)
            .join(AuditLog, AuditLog.target_id == ShareLink.id)
            .where(
                AuditLog.actor_user_id == user_id,
                AuditLog.action == "share_link.redeemed",
                ShareLink.kind == ShareLinkKind.COACH_UNIQUE,
            )
        )
        found = [*replaced.scalars(), *invited.scalars()]
        # An invite already rewritten by an earlier erasure is not an address.
        return [email for email in found if email and not email.endswith("@invalid")]

    async def emails_held_by_others(
        self, emails: Sequence[str], user_ids: Sequence[UUID]
    ) -> list[str]:
        result = await self._session.execute(
            select(User.email).where(User.email.in_(emails), User.id.not_in(user_ids))
        )
        return list(result.scalars())

    async def cancel_email_changes_to(self, emails: Sequence[str], now: datetime) -> None:
        """Anyone's email change towards these addresses, open or spent. `emails` are lower-case."""
        await self._session.execute(
            update(OneTimeToken)
            .where(func.lower(OneTimeToken.payload["new_email"].astext).in_(emails))
            .values(
                payload=None,
                delivery_ciphertext=None,
                used_at=func.coalesce(OneTimeToken.used_at, now),
            )
            .execution_options(synchronize_session=False)
        )

    async def rewrite_reasons(self, emails: Sequence[str], rewrite: Callable[[str], str]) -> None:
        """Admin free text about anyone may quote an erased address. `emails` are lower-case."""
        for model in (UserErasure, UserStatusChange, ImpersonationSession):
            quoted = or_(
                *(func.lower(model.reason).contains(email, autoescape=True) for email in emails)
            )
            rows = await self._session.execute(select(model.id, model.reason).where(quoted))
            for row_id, reason in rows.all():
                await self._session.execute(
                    update(model)
                    .where(model.id == row_id)
                    .values(reason=rewrite(reason))
                    .execution_options(synchronize_session=False)
                )

    async def delete_email_history(self, user_ids: Sequence[UUID]) -> None:
        await self._session.execute(
            delete(UserEmailHistory).where(UserEmailHistory.user_id.in_(user_ids))
        )
```

`Callable` comes from `collections.abc`. Update the `scrub_reasons` docstring: the sentence about `user_erasures.reason` now reads "`user_erasures.reason` is kept until the D-06 purge, with email addresses redacted by `rewrite_reasons`."

**Step 4: Write the service changes**

`src/services/erasure.py`:

Imports and constant:

```python
from functools import partial
from re import IGNORECASE, escape, sub
```

```python
_ERASED_EMAIL_MARK = "[erased email]"
_REASON_MAX_LENGTH = 500  # width of the reason columns; the mark can be longer than an address
```

In `erase()`, replace the block from `ledger_ids: dict[UUID, UUID] = {}` through the anonymise loop with the code below. The order matters: invites and other users' tokens are handled **before** `users.email` is overwritten, so a concurrent confirm cannot deadlock with this transaction.

```python
            user_ids = [user.id for user in users]
            owners = await self._address_owners(users)
            addresses = list(owners)
            held = await self._erasure.emails_held_by_others(addresses, user_ids)
            reclaimed = {email.lower() for email in held}
            for address, owner_id in owners.items():
                if address not in reclaimed:
                    await self._erasure.replace_share_link_email(
                        address, _placeholder_email(owner_id)
                    )
            await self._erasure.cancel_email_changes_to(addresses, now)
            redacted = None if reason is None else _redact_emails(reason, addresses)
            ledger_ids: dict[UUID, UUID] = {}
            for user in users:
                ledger_ids[user.id] = await self._anonymise_user(
                    user, admin_id, redacted, unusable_hash, now
                )
            await self._erasure.rewrite_reasons(
                addresses, partial(_redact_emails, emails=addresses)
            )
            await self._erasure.delete_email_history(user_ids)
            old_slug = await self._anonymise_roles(target, profiles)
```

Delete the now duplicated `user_ids = [user.id for user in users]` line below it.

Add the private method to the class:

```python
    async def _address_owners(self, users: list[User]) -> dict[str, UUID]:
        """Every known address (lower-case) of the erased users, mapped to its owner."""
        owners: dict[str, UUID] = {}
        for user in users:
            for email in await self._erasure.earlier_emails(user.id):
                owners[email.lower()] = user.id
        owners.update({user.email.lower(): user.id for user in users})  # current wins
        return owners
```

In `_anonymise_user` remove `await self._erasure.replace_share_link_email(original_email, placeholder)` and set `placeholder = _placeholder_email(user.id)`.

Add at the bottom of the module:

```python
def _placeholder_email(user_id: UUID) -> str:
    return f"erased+{user_id}@invalid"


def _redact_emails(text: str, emails: list[str]) -> str:
    """Whole addresses only: erasing `ann@` must not cut `joann@` in half."""
    for email in sorted(emails, key=len, reverse=True):
        pattern = rf"(?<![\w+-])(?<!\w\.){escape(email)}(?![\w-]|\.\w)"
        text = sub(pattern, _ERASED_EMAIL_MARK, text, flags=IGNORECASE)
    return text[:_REASON_MAX_LENGTH]
```

**Step 5: Run tests**

Run: `uv run pytest tests/e2e/test_admin_erasure.py tests/integration/test_erasure_race.py tests/integration/test_erasure_concurrency_findings.py tests/integration/test_identity_jobs.py -q`
Expected: PASS.

**Step 6: Commit**

```bash
git add src/repositories/erasure.py src/services/erasure.py tests/e2e/test_admin_erasure.py
git commit -m "fix(erasure): remove earlier email addresses everywhere (TASK-001 US-01.13)"
```

---

### Task 5: Final verification

Run each and record the output:

```bash
uv run pytest -q
uv run ruff check .
uv run ruff format --check .
uv run mypy .
git diff --stat origin/development
```

Expected: all green. Check against `.claude/DOD.md` (Standard tier). If `specs/` describes the data model or erasure flow (`specs/MANIFEST.md`), add `user_email_history` and migration 0011 there.

## Out of scope

`casefold()` also appears in `src/services/auth.py:164` (password reset recheck) and `src/services/email_change.py:76` (same-address check). Neither is coach invite matching; do not change them here.
