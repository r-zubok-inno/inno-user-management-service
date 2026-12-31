# P3 Admin Phase Implementation Plan

**Task:** TASK-003

> **For Claude:** Use `git-worktrees` to create isolated workspace, then implement with `coder` skill.

**Goal:** Ship the Epic-01 P3 admin surface (US-01.01 trainer provisioning, US-01.07 impersonation, US-01.12 deactivate/reactivate, US-01.13 GDPR erasure, plus directory/detail/PATCH/resend-invite) with the TASK-002 rules R-01 (admin 403 on direct parent actions), R-02 (`409 TENANT_NOT_EMPTY` on trainer erase) and R-04 (`409 TARGET_NOT_ACTIVE` on impersonation).

**Architecture:** Same layering as P1/P2: `api/v1/admin/routes.py` and `POST /auth/impersonation/exit` -> `AdminService` / `ImpersonationService` / `ErasureService` (services own transactions) -> repositories -> models. Impersonation is a refresh-token family flagged with `act_user_id`, backed by an `impersonation_sessions` row that `get_principal` checks on every `act` request. A pure-ASGI-style HTTP middleware writes the fail-closed per-request audit row before the handler runs.

**Tech Stack:** Python 3.14, FastAPI, SQLAlchemy 2 async + asyncpg, Alembic, PostgreSQL 16 (`pg_trgm`), Redis (fakeredis in tests), ARQ, pytest (`asyncio_mode=auto`, marker `integration` needs Docker), ruff, mypy, uv.

---

## Scope, prerequisites, repository reality check

Sources (read them first, they are the contract; this plan does not repeat them): `specs/api-designer-spec.md` section "Module: Admin" and "POST /auth/impersonation/exit", `specs/architect-architecture.md` sections "[TASK-001]" (1, 3, 4) and "[TASK-002]" (R-01, R-02, R-04), `tasks/TASK-001/requirements-analyst-requirements.md` FR-020..FR-025, `tasks/TASK-002/requirements-analyst-requirements.md`.

**Prerequisite:** the TASK-002 code (`TENANT_NOT_EMPTY`/`TARGET_NOT_ACTIVE` codes, `TenancyRepository.trainer_occupancy`, `redeemable_share_link_clause`, `DELETE /trainer/players/{player_id}`) is on branch `feature/task-002-trainer-link-end` (commit `b8455c5`), not on `main`. Create the TASK-003 worktree from that branch (or from `main` after it merges). Baseline: run `uv run pytest -q` first and record the pass count.

Verified facts that shape this plan:

| Fact | Consequence |
|:---|:---|
| No `src/api/v1/admin/`, no `impersonation_sessions`, `user_erasures` tables, no `pg_trgm` (migrations stop at `0003`) | Task 1 adds migration `0004`. |
| `get_principal` raises `401` for any token with `act` ("fail closed until P3", `src/api/deps.py`) | Task 6 replaces it with the session check. |
| `AccessTokenCodec.issue(act=...)` and `AccessClaims.act` already exist | No claim-format change, only an optional expiry cap (Task 4). |
| `PrincipalCache` is one Redis hash per user (field per tenant), not `principal:*:{trainer_id}` keys | The old spec wording "delete `principal:*:{trainer_id}` keys" could not be done literally; the spec was amended on 2026-12-16 to match. Task 11 invalidates the affected users by id (decision D-08). |
| `UnitOfWork.begin()` translates `IntegrityError` by constraint name (`uq_users_email`, `uq_trainer_profiles_slug`) | Provisioning flushes inside the block and relies on it. No pre-checks. |
| `ck_share_links_kind_shape` requires `target_email` for `coach_unique` links | Erasure replaces the email with the placeholder instead of nulling it (Task 12). |
| `ErasureResponse`/`AdminUserSummary` in the spec type `email` as `EmailStr`; erased rows hold `erased+<uuid>@invalid` | `EmailStr` rejects `.invalid` in responses. Response schemas use `str` (decision D-09). |
| No `/me/players` routes and no share-link redemption service exist yet | The R-01 route-level 403 tests for those routes and the `FOR SHARE` hook in redemption travel with the plan that adds them. This plan adds the `FOR SHARE` helper and applies it to the one existing occupancy-creating path (`PlayerService.create`). See "Deferred acceptance items". |

## Decisions taken in this plan (flag the ones marked CONFIRM)

**Revision 2026-12-16 (amended admin deactivate/reactivate spec):** D-05, D-06, D-08 and D-10 are revised below to match `specs/architect-architecture.md` [TASK-003] and `specs/api-designer-spec.md` ("POST /admin/users/{user_id}/deactivate and /reactivate"). Affected tasks: 1 (new `user_status_changes` table, nullable `impersonation_sessions.reason`), 2 (retention bounds, `PURGE_ERASURE_LEDGER`), 11 (rewritten), 12 (HKDF hash, reason scrub, audit metadata), 13 (ledger purge), 15 (specs already amended). No other task changes.

| ID | Decision | Why |
|:---|:---|:---|
| D-01 | Impersonation session = `impersonation_sessions` row keyed by the refresh `family_id`. `refresh_tokens.act_user_id` marks the family and is copied to every successor. Exit, expiry and target deactivation close the session and revoke the family. | The access JWT `jti` is random per token; the family id is the stable handle (`fid` claim). Spec says "revokes the `jti`": closing the session invalidates every access token of the family, which is a superset. |
| D-02 | Session TTL 60 min (`impersonation_ttl_minutes`). The refresh row expiry equals the session expiry and successors inherit it. Access tokens are capped at the session expiry. | `exp <= 60 min` (FR-025). |
| D-03 | Admin routes use one dependency `require_admin`: `act` present -> `403 IMPERSONATION_FORBIDDEN`, else role must be `super_admin` -> `403 FORBIDDEN`. `act` is checked first because an impersonated token never has role `super_admin` and would otherwise get the wrong code. | Spec: impersonated principal on `/admin/*` is `IMPERSONATION_FORBIDDEN`. |
| D-04 | Per-request impersonation audit is an HTTP middleware that decodes the bearer token itself (no DB read), inserts the row in its own session/transaction, and returns `503 AUDIT_UNAVAILABLE` without calling the handler on failure. It also sets `X-Impersonated-By`. It audits every request that carries a validly signed, unexpired `act` token, including ones the handler then rejects. | NFR-007 100 % coverage; fail-closed. |
| D-05 | (revised 2026-12-16, `specs/architect-architecture.md` [TASK-003]) Transition table: `active -> inactive` on deactivate, `inactive -> active` on reactivate, anything else `409 INVALID_STATE_TRANSITION`; `pending` is never deactivatable (use erasure); `deleted` -> `409 USER_ERASED`. **Check order: `404` -> `403 FORBIDDEN` (target is `super_admin` or the caller) -> `409 USER_ERASED` -> `409 INVALID_STATE_TRANSITION`.** Deactivating a parent does not deactivate child logins (open product question, CONFIRM with spec owner). | Same authorisation-before-state order as erasure (R-02) and impersonation (R-04). Avoids admin lock-out. |
| D-06 | (revised) `legal_retention_until = add_years(erased_at.date(), erasure_retention_years)`, computed once and stored on the row. `erasure_retention_years` default `7` (placeholder, CONFIRM with the DPO, must be >= backup retention) and validated `1..10`. A nightly job `purge_erasure_ledger` deletes `user_erasures` rows with `legal_retention_until < today` in batches of 500 (Task 13). `original_email_hash` uses an HKDF-derived key (`info=b"erasure-email"`), not the raw `hash_salt`. | Storage limitation: a ledger that is never purged keeps pseudonymous personal data forever. Key separation: a leaked IP/UA HMAC key must not confirm erased emails. |
| D-07 | Erasure does not delete stored objects (avatar, logo). It nulls the keys. Object purge is a follow-up job. | Keeps the DB transaction free of storage IO; open item OI-03.1. |
| D-08 | (revised) Trainer deactivate/reactivate invalidates, after commit, the `principal:{user_id}` hash of the trainer and of every user whose cached context depends on the trainer: owners and child logins of profiles with an **active** link and `is_active` profile, and **active** coaches. Ids are read inside the transaction after `get_for_update` on the trainer. `invalidate_many` uses one `pipeline(transaction=True)` per chunk of 500 users (`INCR principal_gen`, `EXPIRE`, `DEL` per user). A `RedisError` after commit is caught, logged as `principal_cache.invalidate_failed` (`user_count`, `trainer_id` only) and the request still returns `200`; the 30 s TTL is the bound. No `SCAN`, no `principal:*:{trainer_id}` keys (they do not exist). | Per-user hash layout. Correctness does not depend on invalidation (`player_trainer_ids` requires an active trainer). A Redis outage must not turn a committed change into a 500 that makes a retry return a misleading 409. |
| D-09 | `AdminUserSummary.email`, `AdminUserDetail.email`, response emails are `str`, request emails are `EmailStr`. | See table above. |
| D-10 | (revised, supersedes "reason in `audit_log.metadata`") Free-text admin reasons are **never** written to append-only `audit_log`. Deactivate/reactivate: `user_status_changes.reason`, audit metadata `{"status_change_id": "<uuid>", "reason_provided": "true"\|"false"}`. Impersonation: `impersonation_sessions.reason` (now nullable), audit metadata `{"session_id": "<uuid>"}`. Erasure: `user_erasures.reason` (kept until the D-06 purge), audit metadata gets `erasure_id` and `reason_provided`. On erasure of user X: `user_status_changes.reason` and `impersonation_sessions.reason` of X are set to `NULL`. Residual risk (a reason on user Y's row that names X) is accepted, CONFIRM with the DPO. | `audit_log` has `INSERT, SELECT` only, so text cannot be scrubbed; that breaks FR-024. |
| D-11 | Erasure also replaces the erased user's email inside `share_links.target_email` (any tenant) and clears `one_time_tokens.payload` / `delivery_ciphertext`. | "No plaintext copy of the email survives in any table" (FR-024). |

## File map

| Action | Path |
|:---|:---|
| Create | `src/db/migrations/versions/0004_admin_phase.py` |
| Modify | `src/models/identity.py` (3 models, 1 column, 1 index), `src/core/logging.py`, `src/core/config.py`, `src/core/ports.py`, `src/core/rate_limit.py`, `src/core/security.py` (expiry cap), `src/services/sessions.py`, `src/services/auth.py`, `src/services/factory.py`, `src/services/players.py`, `src/services/principal_cache.py`, `src/repositories/users.py`, `src/repositories/tenancy.py`, `src/repositories/refresh_tokens.py`, `src/api/deps.py`, `src/api/errors.py`, `src/api/providers.py`, `src/api/v1/router.py`, `src/api/v1/auth/routes.py`, `src/api/v1/auth/schemas.py`, `src/main.py`, `src/jobs/identity_jobs.py`, `src/jobs/worker.py` |
| Create | `src/repositories/impersonation.py`, `src/repositories/admin.py`, `src/repositories/erasure.py` (also `scrub_reasons`, `delete_past_retention`), `src/services/impersonation.py`, `src/services/admin.py`, `src/services/erasure.py`, `src/api/impersonation.py` (middleware), `src/api/v1/admin/__init__.py`, `src/api/v1/admin/routes.py`, `src/api/v1/admin/schemas.py` |
| Tests | `tests/unit/test_config.py`, `tests/unit/test_access_token_codec.py`, `tests/unit/test_admin_helpers.py`, `tests/integration/test_migrations.py`, `tests/integration/test_impersonation_service.py`, `tests/integration/test_admin_service.py`, `tests/integration/test_admin_service_status.py`, `tests/integration/test_tenant_user_ids.py`, `tests/unit/test_logging.py`, `tests/unit/test_principal_cache.py`, `tests/integration/test_erasure_service.py`, `tests/integration/test_erasure_race.py`, `tests/integration/test_identity_jobs.py`, `tests/e2e/test_impersonation_routes.py`, `tests/e2e/test_admin_routes.py`, `tests/e2e/test_admin_erasure.py`, `tests/e2e/test_r01_super_admin_forbidden.py`, `tests/helpers.py` |

## Deferred acceptance items (must be carried by the plans that add the code)

| Item | Carried by |
|:---|:---|
| R-01: one e2e `403` per route for a direct super_admin token on `POST /me/players`, `POST /me/players/{id}/login`, `POST /me/approvals/{id}/approve\|deny`, and one success through an impersonated token with the audit row | The plan that adds those routes (P2 remainder / P4). Task 14 covers every route that exists today and proves the mechanism. |
| R-02 `FOR SHARE` in share-link redemption (player and coach), share-link creation, coach activation | Same plans. Task 12 adds `UserRepository.lock_active_trainer_for_share` and uses it in `PlayerService.create`. |
| R-03 approval expiry | P4 plan. |
| OI-02.2 (`ACTIVE_COMMITMENTS` can still block trainer erasure) | Epic-02 policy; not solvable here. |
| OI-03.1 purge of avatar/logo objects of erased users | Follow-up job (not scheduled). |

## Test conventions used below

Imports first, module constants, fixtures, tests (`test__<component>__<behavior>`), helpers last. Integration and e2e modules set `pytestmark = mark.integration`. Services are built with the `builder` fixture (`tests/conftest.py`); e2e uses the `client`, `db_session`, `hasher`, `clock` fixtures and `login`/`bearer` from `tests/e2e/conftest.py`. Touch `db_session` only inside `async with db_session.begin()` or `tests.helpers.read(...)`. Run commands use `uv run`. Placeholders such as `<ADMIN_USER_ID>` never appear in code; tests use fixtures.

---

### Task 1: Migration 0004 and ORM models

**Files:**
- Create: `src/db/migrations/versions/0004_admin_phase.py`
- Modify: `src/models/identity.py` (add `act_user_id` to `RefreshToken`, add `ImpersonationSession` (nullable `reason`), `UserErasure`, `UserStatusChange`, index on `User`)
- Modify: `tests/conftest.py` (`_truncate`: add `user_erasures, impersonation_sessions, user_status_changes` to the TRUNCATE list; `user_erasures` has no FK so `CASCADE` would not reach it)
- Test: `tests/integration/test_migrations.py`

**Step 1: Write the failing test**

In `tests/integration/test_migrations.py` add `"impersonation_sessions"`, `"user_erasures"` and `"user_status_changes"` to `_EXPECTED_TABLES` and append:

```python
async def test__migration_0004__adds_trigram_indexes_and_act_column(
    migrated_engine: AsyncEngine,
) -> None:
    async with migrated_engine.connect() as connection:
        indexes = {
            row[0]
            for row in await connection.execute(text("SELECT indexname FROM pg_indexes"))
        }
        columns = {
            row[0]
            for row in await connection.execute(
                text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = 'refresh_tokens'"
                )
            )
        }

    assert {"ix_users_email_trgm", "ix_profiles_full_name_trgm", "ix_users_created_at_id"} <= indexes
    assert "act_user_id" in columns


async def test__migration_0004__reason_columns_are_scrubbable(
    migrated_engine: AsyncEngine,
) -> None:
    """D-10: reasons live in mutable tables and must be NULL-able so erasure can scrub them."""
    async with migrated_engine.connect() as connection:
        rows = await connection.execute(
            text(
                "SELECT table_name, is_nullable FROM information_schema.columns "
                "WHERE column_name = 'reason' "
                "AND table_name IN ('impersonation_sessions', 'user_status_changes')"
            )
        )
        nullable = {table: is_nullable for table, is_nullable in rows}

    assert nullable == {"impersonation_sessions": "YES", "user_status_changes": "YES"}
```

**Step 2: Run test to verify it fails**

Run: `uv run pytest tests/integration/test_migrations.py -q`
Expected: FAIL (`impersonation_sessions` / `user_status_changes` not in tables, indexes missing). Needs Docker.

**Step 3: Write minimal implementation**

`src/models/identity.py`: add imports `Date`, `date` and `from src.models.columns import enum_column` (if not imported); extend `User.__table_args__` and `RefreshToken`, then add the two models.

```python
class User(TimestampMixin, Base):
    __tablename__ = "users"
    __table_args__ = (
        Index("ix_users_role_status", "role", "status"),
        Index("ix_users_created_at_id", "created_at", "id"),  # keyset order of the admin directory
    )
```

In `RefreshToken` (after `trainer_id`):

```python
    # Set only on impersonation families (TASK-003 D-01); copied to every successor.
    act_user_id: Mapped[UUID | None] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
```

Append at the end of the module:

```python
class ImpersonationSession(TimestampMixin, Base):
    __tablename__ = "impersonation_sessions"
    __table_args__ = (
        Index(
            "ix_impersonation_open_expires",
            "expires_at",
            postgresql_where=text("ended_at IS NULL"),
        ),
        Index("ix_impersonation_sessions_target_user_id", "target_user_id"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid7)
    admin_user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    target_user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    family_id: Mapped[UUID] = mapped_column(unique=True)  # refresh family; the `fid` claim
    # NULL-able: scrubbed when the target is erased (TASK-003 D-10). The API still requires min_length=5.
    reason: Mapped[str | None] = mapped_column(String(500))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    end_reason: Mapped[str | None] = mapped_column(String(16))  # exit | expired | deactivated | erased


class UserStatusChange(Base):
    """Status history of admin deactivate/reactivate. Holds the free-text reason (D-10).

    The reason is kept here, not in the append-only `audit_log`, so erasure can scrub it.
    """

    __tablename__ = "user_status_changes"
    __table_args__ = (Index("ix_user_status_changes_user_id_occurred_at", "user_id", "occurred_at"),)

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid7)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    actor_user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    from_status: Mapped[UserStatus] = mapped_column(enum_column(UserStatus, "from_status"))
    to_status: Mapped[UserStatus] = mapped_column(enum_column(UserStatus, "to_status"))
    reason: Mapped[str | None] = mapped_column(String(500))
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class UserErasure(Base):
    """Retention ledger (BR-011). `original_user_id` has no FK on purpose."""

    __tablename__ = "user_erasures"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid7)
    original_user_id: Mapped[UUID] = mapped_column(unique=True)
    original_email_hash: Mapped[str] = mapped_column(String(64))
    erased_by: Mapped[UUID]
    reason: Mapped[str | None] = mapped_column(String(500))
    erased_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    legal_retention_until: Mapped[date] = mapped_column(Date)
```

`src/db/migrations/versions/0004_admin_phase.py`:

```python
"""admin phase: impersonation_sessions, user_erasures, user_status_changes, refresh_tokens.act_user_id, trigram indexes

Revision ID: 0004
Revises: 0003
"""

from datetime import datetime
from os import environ
from re import fullmatch

import sqlalchemy as sa
from alembic import op

_STATUSES = "'pending','active','inactive','deleted'"  # same literal as 0001

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def _timestamps() -> list[sa.Column[datetime]]:
    return [
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    ]


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")

    op.add_column("refresh_tokens", sa.Column("act_user_id", sa.Uuid(), nullable=True))
    op.create_foreign_key(
        "fk_refresh_tokens_act_user_id_users",
        "refresh_tokens",
        "users",
        ["act_user_id"],
        ["id"],
        ondelete="RESTRICT",
    )

    op.create_table(
        "impersonation_sessions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("admin_user_id", sa.Uuid(), nullable=False),
        sa.Column("target_user_id", sa.Uuid(), nullable=False),
        sa.Column("family_id", sa.Uuid(), nullable=False),
        sa.Column("reason", sa.String(500), nullable=True),  # scrubbed on erasure (D-10)
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("end_reason", sa.String(16), nullable=True),
        *_timestamps(),
        sa.PrimaryKeyConstraint("id", name="pk_impersonation_sessions"),
        sa.UniqueConstraint("family_id", name="uq_impersonation_sessions_family_id"),
        sa.ForeignKeyConstraint(
            ["admin_user_id"],
            ["users.id"],
            name="fk_impersonation_sessions_admin_user_id_users",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["target_user_id"],
            ["users.id"],
            name="fk_impersonation_sessions_target_user_id_users",
            ondelete="RESTRICT",
        ),
    )
    op.create_index(
        "ix_impersonation_open_expires",
        "impersonation_sessions",
        ["expires_at"],
        postgresql_where=sa.text("ended_at IS NULL"),
    )
    op.create_index(
        "ix_impersonation_sessions_target_user_id", "impersonation_sessions", ["target_user_id"]
    )

    op.create_table(
        "user_erasures",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("original_user_id", sa.Uuid(), nullable=False),
        sa.Column("original_email_hash", sa.String(64), nullable=False),
        sa.Column("erased_by", sa.Uuid(), nullable=False),
        sa.Column("reason", sa.String(500), nullable=True),
        sa.Column("erased_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("legal_retention_until", sa.Date(), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_user_erasures"),
        sa.UniqueConstraint("original_user_id", name="uq_user_erasures_original_user_id"),
    )

    op.create_table(
        "user_status_changes",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("actor_user_id", sa.Uuid(), nullable=False),
        sa.Column("from_status", sa.String(32), nullable=False),
        sa.Column("to_status", sa.String(32), nullable=False),
        sa.Column("reason", sa.String(500), nullable=True),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_user_status_changes"),
        # `users.status` is a String(32) with a CHECK in 0001, not a PG enum: mirror that.
        sa.CheckConstraint(f"from_status IN ({_STATUSES})", name="ck_user_status_changes_from_status"),
        sa.CheckConstraint(f"to_status IN ({_STATUSES})", name="ck_user_status_changes_to_status"),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name="fk_user_status_changes_user_id_users", ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(
            ["actor_user_id"],
            ["users.id"],
            name="fk_user_status_changes_actor_user_id_users",
            ondelete="RESTRICT",
        ),
    )
    op.create_index(
        "ix_user_status_changes_user_id_occurred_at", "user_status_changes", ["user_id", "occurred_at"]
    )

    op.create_index("ix_users_created_at_id", "users", ["created_at", "id"])
    # Expression indexes: the admin query must use the identical expressions (repositories/admin.py).
    op.execute("CREATE INDEX ix_users_email_trgm ON users USING gin ((email::text) gin_trgm_ops)")
    op.execute(
        "CREATE INDEX ix_profiles_full_name_trgm ON profiles "
        "USING gin ((first_name || ' ' || last_name) gin_trgm_ops)"
    )
    _grant_app_role()


def downgrade() -> None:
    op.execute("DROP INDEX ix_profiles_full_name_trgm")
    op.execute("DROP INDEX ix_users_email_trgm")
    op.drop_index("ix_users_created_at_id", table_name="users")
    op.drop_table("user_erasures")
    op.drop_table("user_status_changes")
    op.drop_table("impersonation_sessions")
    op.drop_constraint("fk_refresh_tokens_act_user_id_users", "refresh_tokens", type_="foreignkey")
    op.drop_column("refresh_tokens", "act_user_id")
    # pg_trgm stays: other objects may rely on it.


def _grant_app_role() -> None:
    """New tables are plain DML tables. audit_log keeps its 0001 restrictions."""
    role = environ.get("APP_DB_ROLE")
    if not role:
        return
    if fullmatch(r"[a-z_][a-z0-9_]{0,62}", role) is None:
        raise ValueError("APP_DB_ROLE must be a lower-case SQL identifier")
    quoted = op.get_bind().dialect.identifier_preparer.quote(role)
    op.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {quoted}")
    op.execute(f"REVOKE UPDATE, DELETE, TRUNCATE ON audit_log FROM {quoted}")
```

**Step 4: Run test to verify it passes**

Run: `uv run pytest tests/integration/test_migrations.py -q`
Expected: PASS, including the existing `matches_orm_metadata` and upgrade/downgrade tests. Check how `enum_column` names its CHECK constraint in `src/models/identity.py`/`src/db/base.py` and use the identical naming convention in the migration, otherwise `matches_orm_metadata` reports drift. If `matches_orm_metadata` reports only the two trigram expression indexes, SQLAlchemy skipped them with a warning; if it fails on them, filter them in that test with `include_object=lambda obj, name, type_, reflected, compare_to: not (type_ == "index" and name.endswith("_trgm"))`.

**Step 5: Commit**

```bash
git add src/db/migrations/versions/0004_admin_phase.py src/models/identity.py tests/integration/test_migrations.py
git commit -m "feat(db): add impersonation_sessions, user_erasures, user_status_changes, act_user_id and trigram indexes (TASK-003)"
```

---

### Task 2: Settings, job and email-template names, rate rule

**Files:**
- Modify: `src/core/config.py`, `src/core/ports.py`, `src/core/rate_limit.py`
- Test: `tests/unit/test_config.py`

**Step 1: Write the failing test**

Append to `tests/unit/test_config.py` (reuse the module's existing settings factory; if it has none, build `Settings(_env_file=None, database_url=..., redis_url=..., jwt_signing_key="k"*32, hash_salt="s"*16, delivery_encryption_key="d"*32)` as `tests/conftest.py::settings` does):

```python
def test__settings__admin_defaults(settings: Settings) -> None:
    assert settings.impersonation_ttl == timedelta(minutes=60)
    assert settings.erasure_retention_years == 7


@mark.parametrize("years", [0, 11, -1])
def test__settings__erasure_retention_years_outside_1_to_10_is_rejected(years: int) -> None:
    with raises(ValidationError):
        Settings(
            _env_file=None,
            database_url="postgresql+asyncpg://u:p@localhost/db",
            redis_url="redis://localhost:6379/0",
            jwt_signing_key="k" * 32,
            hash_salt="s" * 16,
            delivery_encryption_key="d" * 32,
            erasure_retention_years=years,
        )
```

(add `from datetime import timedelta`, `from pydantic import ValidationError`, `from pytest import mark, raises` and `from src.core.config import Settings` if missing; mirror the keyword arguments of `tests/conftest.py::settings` exactly if they differ from the ones above).

**Step 2: Run test to verify it fails**

Run: `uv run pytest tests/unit/test_config.py -q`
Expected: FAIL with `AttributeError: 'Settings' object has no attribute 'impersonation_ttl'`.

**Step 3: Write minimal implementation**

`src/core/config.py`, in `Settings` after `trainer_setup_ttl_hours`:

```python
    impersonation_ttl_minutes: int = 60
    # CONFIRM with the DPO (plan D-06): must be >= database backup retention. Bounds stop typos.
    erasure_retention_years: int = Field(default=7, ge=1, le=10)
```

and next to the other properties:

```python
    @property
    def impersonation_ttl(self) -> timedelta:
        return timedelta(minutes=self.impersonation_ttl_minutes)
```

Add `from pydantic import Field` to `src/core/config.py` if missing.

`src/core/ports.py`: add `SEND_TRAINER_INVITE = "send_trainer_invite"` and `PURGE_ERASURE_LEDGER = "purge_erasure_ledger"` to `JobName` and `TRAINER_INVITE = "trainer_invite"` to `EmailTemplate`.

`src/core/rate_limit.py`: after `VERIFY_RESEND_PER_USER`:

```python
RESEND_INVITE_PER_TARGET = RateRule("resend_invite_target", 3, 3600)
```

**Step 4: Run test to verify it passes**

Run: `uv run pytest tests/unit -q`
Expected: PASS

**Step 5: Commit**

```bash
git add src/core tests/unit/test_config.py
git commit -m "feat(core): add admin settings, trainer-invite names and resend-invite rate rule (TASK-003)"
```

---

### Task 3: `send_trainer_invite` job and worker registration

**Files:**
- Modify: `src/jobs/identity_jobs.py`, `src/jobs/worker.py`
- Test: `tests/integration/test_identity_jobs.py`

**Step 1: Write the failing test**

Add `send_trainer_invite` to the module's import from `src.jobs.identity_jobs`, then append:

```python
async def test__send_trainer_invite__sends_setup_link_to_the_trainer(
    db_session: AsyncSession,
    settings: Settings,
    clock: FrozenClock,
    hasher: PasswordHasher,
    session_factory_for_jobs: object,
) -> None:
    ott_id, email = await _seed(db_session, hasher, clock, OneTimeTokenPurpose.TRAINER_SETUP)
    sender = RecordingEmailSender()

    await send_trainer_invite(_ctx(session_factory_for_jobs, sender, settings, clock), ott_id=ott_id)

    assert [(sent.to, sent.template) for sent in sender.sent] == [
        (email, EmailTemplate.TRAINER_INVITE)
    ]
    assert sender.sent[0].link == f"{settings.frontend_base_url}/trainer-setup?token=raw-token"
```

**Step 2: Run test to verify it fails**

Run: `uv run pytest tests/integration/test_identity_jobs.py -q`
Expected: FAIL with `ImportError: cannot import name 'send_trainer_invite'`.

**Step 3: Write minimal implementation**

`src/jobs/identity_jobs.py`, after `send_verification_email`:

```python
async def send_trainer_invite(ctx: Mapping[str, Any], *, ott_id: str) -> None:
    await _send(
        ctx,
        ott_id,
        OneTimeTokenPurpose.TRAINER_SETUP,
        EmailTemplate.TRAINER_INVITE,
        "trainer-setup",
    )
```

`src/jobs/worker.py`: import it and register: `functions = [send_password_reset, send_verification_email, send_trainer_invite]`.

**Step 4: Run test to verify it passes**

Run: `uv run pytest tests/integration/test_identity_jobs.py tests/unit -q`
Expected: PASS

**Step 5: Commit**

```bash
git add src/jobs tests/integration/test_identity_jobs.py
git commit -m "feat(jobs): add send_trainer_invite job (TASK-003)"
```

---

### Task 4: Thread `act_user_id` and an expiry cap through tokens and refresh rotation

**Files:**
- Modify: `src/core/security.py` (`AccessTokenCodec.issue`, new `ttl_seconds`), `src/services/sessions.py`, `src/services/auth.py` (two `access_for` calls)
- Test: `tests/unit/test_access_token_codec.py`, `tests/integration/test_impersonation_service.py` (new file, first test)
- Modify: `tests/helpers.py` (add `create_admin`, `make_ctx`)

**Step 1: Write the failing tests**

`tests/helpers.py` (imports: `from src.core.context import RequestContext`):

```python
async def create_admin(
    session: AsyncSession, hasher: PasswordHasher, *, email: str = "admin@example.com"
) -> User:
    return await create_user(
        session, hasher, email=email, role=Role.SUPER_ADMIN, email_verified=True
    )


def make_ctx(request_id: str = "req-00000001") -> RequestContext:
    return RequestContext(ip="127.0.0.1", ip_hash="ip-hash", ua_hash=None, request_id=request_id)
```

`tests/unit/test_access_token_codec.py`:

```python
def test__codec__expiry_cap_shortens_the_token_and_ttl(
    codec: AccessTokenCodec, clock: FrozenClock
) -> None:
    cap = clock.now() + timedelta(minutes=5)

    claims = codec.decode(
        codec.issue(
            user_id=uuid4(), role=Role.PLAYER, trainer_id=None, family_id=uuid4(), expires_at=cap
        )
    )

    assert claims.expires_at == cap
    assert codec.ttl_seconds(cap) == 300


def test__codec__expiry_cap_never_extends_the_ttl(
    codec: AccessTokenCodec, clock: FrozenClock
) -> None:
    assert codec.ttl_seconds(clock.now() + timedelta(hours=2)) == codec.expires_in
```

`tests/integration/test_impersonation_service.py` (new):

```python
from collections.abc import Awaitable
from datetime import timedelta

from pytest import mark
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.security import PasswordHasher
from src.models.enums import UserStatus
from src.repositories.audit import AuditRepository
from src.repositories.refresh_tokens import RefreshTokenRepository
from src.services.audit import AuditService
from src.services.factory import ServiceDeps
from src.services.sessions import Rotated, SessionService
from tests.fakes.clock import FrozenClock
from tests.helpers import create_admin, create_user, make_ctx

pytestmark = mark.integration


def _sessions(session: AsyncSession, deps: ServiceDeps) -> SessionService:
    return SessionService(
        tokens=RefreshTokenRepository(session),
        audit=AuditService(AuditRepository(session), deps.clock),
        codec=deps.codec,
        clock=deps.clock,
        refresh_ttl=deps.settings.refresh_ttl,
        grace=timedelta(seconds=deps.settings.refresh_grace_seconds),
    )


async def _allow(_token: object) -> bool:
    return True


async def test__sessions__impersonation_family_keeps_act_and_expiry_across_rotation(
    db_session: AsyncSession, hasher: PasswordHasher, clock: FrozenClock, service_deps: ServiceDeps
) -> None:
    admin = await create_admin(db_session, hasher)
    target = await create_user(db_session, hasher, email="player@example.com")
    sessions = _sessions(db_session, service_deps)
    cap = clock.now() + timedelta(minutes=60)

    async with db_session.begin():
        issued = await sessions.issue_pair(
            target, trainer_id=None, ctx=make_ctx(), act_user_id=admin.id, expires_at=cap
        )
        outcome = await sessions.rotate(issued.refresh_token, ctx=make_ctx(), guard=_allow)

    assert isinstance(outcome, Rotated)
    assert (outcome.act_user_id, outcome.expires_at) == (admin.id, cap)
    assert service_deps.codec.decode(issued.access_token).act == admin.id
```

(Remove the unused `Awaitable`/`UserStatus` imports when you write the file; they are listed only because later tasks of this plan extend the module.)

**Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/unit/test_access_token_codec.py tests/integration/test_impersonation_service.py -q`
Expected: FAIL (`TypeError: issue() got an unexpected keyword argument 'expires_at'`, `issue_pair() ... 'act_user_id'`).

**Step 3: Write minimal implementation**

`src/core/security.py`, `AccessTokenCodec`:

```python
    def ttl_seconds(self, cap: datetime | None = None) -> int:
        """Access TTL in seconds, shortened so the token never outlives `cap` (impersonation)."""
        if cap is None:
            return self.expires_in
        remaining = int((cap - self._clock.now()).total_seconds())
        return max(0, min(self.expires_in, remaining))

    def issue(
        self,
        *,
        user_id: UUID,
        role: Role,
        trainer_id: UUID | None,
        family_id: UUID,
        act: UUID | None = None,
        expires_at: datetime | None = None,
    ) -> str:
        now = self._clock.now()
        expires = now + self._ttl if expires_at is None else min(now + self._ttl, expires_at)
        payload: dict[str, str | int | None] = {
            # ... unchanged claims ...
            "exp": int(expires.timestamp()),
        }
```

`src/services/sessions.py`:

```python
@dataclass(frozen=True)
class Rotated:
    user_id: UUID
    family_id: UUID
    trainer_id: UUID | None
    refresh_token: str
    previous_trainer_id: UUID | None
    act_user_id: UUID | None = None
    expires_at: datetime | None = None  # set only for impersonation families


@dataclass(frozen=True)
class Replayed:
    user_id: UUID
    family_id: UUID
    trainer_id: UUID | None
    refresh_token: str
    act_user_id: UUID | None = None
    expires_at: datetime | None = None
```

`issue_pair` / `access_for` / `_new_refresh_row`:

```python
    async def issue_pair(
        self,
        user: User,
        *,
        trainer_id: UUID | None,
        ctx: RequestContext,
        family_id: UUID | None = None,
        act_user_id: UUID | None = None,
        expires_at: datetime | None = None,
    ) -> IssuedTokens:
        family = family_id or uuid4()
        _, plaintext = self._new_refresh_row(
            user.id, family, trainer_id, ctx, act_user_id=act_user_id, expires_at=expires_at
        )
        await self._tokens.flush()
        return self.access_for(
            user,
            family_id=family,
            trainer_id=trainer_id,
            refresh_token=plaintext,
            act_user_id=act_user_id,
            expires_at=expires_at,
        )

    def access_for(
        self,
        user: User,
        *,
        family_id: UUID,
        trainer_id: UUID | None,
        refresh_token: str,
        act_user_id: UUID | None = None,
        expires_at: datetime | None = None,
    ) -> IssuedTokens:
        access = self._codec.issue(
            user_id=user.id,
            role=user.role,
            trainer_id=trainer_id,
            family_id=family_id,
            act=act_user_id,
            expires_at=expires_at,
        )
        return IssuedTokens(
            access, refresh_token, self._codec.ttl_seconds(expires_at), trainer_id
        )
```

In `rotate`, replace the successor creation and the returned outcome:

```python
        impersonating = row.act_user_id is not None
        successor_id, successor_plaintext = self._new_refresh_row(
            row.user_id,
            row.family_id,
            trainer_id,
            ctx,
            act_user_id=row.act_user_id,
            expires_at=row.expires_at if impersonating else None,  # a session never extends itself
        )
        ...
        return Rotated(
            user_id=row.user_id,
            family_id=row.family_id,
            trainer_id=trainer_id,
            refresh_token=successor_plaintext,
            previous_trainer_id=row.trainer_id,
            act_user_id=row.act_user_id,
            expires_at=row.expires_at if impersonating else None,
        )
```

In `_try_replay` return:

```python
        replayed = Replayed(
            row.user_id,
            row.family_id,
            successor.trainer_id,
            plaintext,
            act_user_id=successor.act_user_id,
            expires_at=successor.expires_at if successor.act_user_id is not None else None,
        )
        return replayed, successor
```

`_new_refresh_row`:

```python
    def _new_refresh_row(
        self,
        user_id: UUID,
        family_id: UUID,
        trainer_id: UUID | None,
        ctx: RequestContext,
        *,
        act_user_id: UUID | None = None,
        expires_at: datetime | None = None,
    ) -> tuple[UUID, str]:
        ...
                act_user_id=act_user_id,
                expires_at=expires_at or self._clock.now() + self._refresh_ttl,
```

`src/services/auth.py`: in `_switch_in_transaction` and `_refresh_in_transaction` extend both `self._sessions.access_for(...)` calls with `act_user_id=outcome.act_user_id, expires_at=outcome.expires_at`.

**Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/unit tests/integration/test_impersonation_service.py tests/integration/test_auth_service_sessions.py tests/integration/test_sessions.py -q`
Expected: PASS (existing session tests prove nothing regressed).

**Step 5: Commit**

```bash
git add src tests
git commit -m "feat(sessions): carry act_user_id and an expiry cap through refresh rotation (TASK-003)"
```

---

### Task 5: `ImpersonationRepository` and `ImpersonationService` (start, exit) with R-04

**Files:**
- Create: `src/repositories/impersonation.py`, `src/services/impersonation.py`
- Modify: `src/services/factory.py` (`impersonation()` builder)
- Test: `tests/integration/test_impersonation_service.py`

**Step 1: Write the failing tests**

Append to `tests/integration/test_impersonation_service.py` (add imports `from pytest import mark, raises`, `from sqlalchemy import select`, `from src.core.errors import DomainError, ErrorCode`, `from src.models.audit import AuditLog`, `from src.models.enums import Role`, `from src.models.identity import ImpersonationSession, RefreshToken`, `from src.services.factory import ServiceBuilder`, `from tests.helpers import read`):

```python
async def test__impersonation_start__issues_scoped_tokens_and_records_session_and_audit(
    db_session: AsyncSession,
    hasher: PasswordHasher,
    clock: FrozenClock,
    builder: ServiceBuilder,
    service_deps: ServiceDeps,
) -> None:
    admin = await create_admin(db_session, hasher)
    target = await create_user(db_session, hasher, email="player@example.com")

    started = await builder.impersonation().start(
        admin_id=admin.id, target_id=target.id, reason="support ticket", ctx=make_ctx()
    )

    claims = service_deps.codec.decode(started.tokens.access_token)
    assert (claims.user_id, claims.act, claims.role) == (target.id, admin.id, Role.PLAYER)
    assert started.expires_at == clock.now() + timedelta(minutes=60)
    assert started.target_user_id == target.id

    async def rows(session: AsyncSession) -> tuple[ImpersonationSession, list[str], list[object]]:
        stored = (await session.execute(select(ImpersonationSession))).scalar_one()
        actions = list((await session.execute(select(AuditLog.action))).scalars())
        acts = list((await session.execute(select(RefreshToken.act_user_id))).scalars())
        return stored, actions, acts

    stored, actions, acts = await read(db_session, rows)
    assert (stored.admin_user_id, stored.target_user_id, stored.family_id) == (
        admin.id,
        target.id,
        claims.family_id,
    )
    assert stored.reason == "support ticket"
    assert "impersonation.started" in actions
    assert acts == [admin.id]


async def test__impersonation_start__super_admin_target_is_forbidden_even_when_inactive(
    db_session: AsyncSession, hasher: PasswordHasher, builder: ServiceBuilder
) -> None:
    admin = await create_admin(db_session, hasher)
    other = await create_user(
        db_session,
        hasher,
        email="admin2@example.com",
        role=Role.SUPER_ADMIN,
        status=UserStatus.INACTIVE,
    )

    with raises(DomainError) as raised:
        await builder.impersonation().start(
            admin_id=admin.id, target_id=other.id, reason="support ticket", ctx=make_ctx()
        )

    assert raised.value.code is ErrorCode.CANNOT_IMPERSONATE_ADMIN


@mark.parametrize("status", [UserStatus.PENDING, UserStatus.INACTIVE, UserStatus.DELETED])
async def test__impersonation_start__non_active_target_is_rejected(
    status: UserStatus, db_session: AsyncSession, hasher: PasswordHasher, builder: ServiceBuilder
) -> None:
    admin = await create_admin(db_session, hasher)
    target = await create_user(db_session, hasher, email="t@example.com", status=status)

    with raises(DomainError) as raised:
        await builder.impersonation().start(
            admin_id=admin.id, target_id=target.id, reason="support ticket", ctx=make_ctx()
        )

    assert raised.value.code is ErrorCode.TARGET_NOT_ACTIVE


async def test__impersonation_start__unknown_target_is_not_found(
    db_session: AsyncSession, hasher: PasswordHasher, builder: ServiceBuilder
) -> None:
    from uuid import uuid4

    admin = await create_admin(db_session, hasher)

    with raises(DomainError) as raised:
        await builder.impersonation().start(
            admin_id=admin.id, target_id=uuid4(), reason="support ticket", ctx=make_ctx()
        )

    assert raised.value.code is ErrorCode.NOT_FOUND


async def test__impersonation_exit__closes_session_revokes_family_and_second_exit_fails(
    db_session: AsyncSession,
    hasher: PasswordHasher,
    builder: ServiceBuilder,
    service_deps: ServiceDeps,
) -> None:
    admin = await create_admin(db_session, hasher)
    target = await create_user(db_session, hasher, email="player@example.com")
    started = await builder.impersonation().start(
        admin_id=admin.id, target_id=target.id, reason="support ticket", ctx=make_ctx()
    )
    family_id = service_deps.codec.decode(started.tokens.access_token).family_id

    await builder.impersonation().exit(family_id=family_id, ctx=make_ctx())

    async def state(session: AsyncSession) -> tuple[str | None, list[bool]]:
        stored = (await session.execute(select(ImpersonationSession))).scalar_one()
        revoked = [
            row.revoked_at is not None
            for row in (await session.execute(select(RefreshToken))).scalars()
        ]
        return stored.end_reason, revoked

    assert await read(db_session, state) == ("exit", [True])
    with raises(DomainError) as raised:
        await builder.impersonation().exit(family_id=family_id, ctx=make_ctx())
    assert raised.value.code is ErrorCode.IMPERSONATION_EXPIRED
```

Move the inline `from uuid import uuid4` to the import block when writing the file.

**Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/integration/test_impersonation_service.py -q`
Expected: FAIL with `AttributeError: 'ServiceBuilder' object has no attribute 'impersonation'`.

**Step 3: Write minimal implementation**

`src/repositories/impersonation.py`:

```python
from datetime import datetime
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.enums import Role, UserStatus
from src.models.identity import ImpersonationSession, User


class ImpersonationRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    def add(self, row: ImpersonationSession) -> None:
        self._session.add(row)

    async def get_open(
        self, *, family_id: UUID, admin_user_id: UUID, target_user_id: UUID, now: datetime
    ) -> ImpersonationSession | None:
        """Open, unexpired, bound to this admin and target, and the admin is still an active admin."""
        result = await self._session.execute(
            select(ImpersonationSession)
            .join(User, User.id == ImpersonationSession.admin_user_id)
            .where(
                ImpersonationSession.family_id == family_id,
                ImpersonationSession.admin_user_id == admin_user_id,
                ImpersonationSession.target_user_id == target_user_id,
                ImpersonationSession.ended_at.is_(None),
                ImpersonationSession.expires_at > now,
                User.status == UserStatus.ACTIVE,
                User.role == Role.SUPER_ADMIN,
            )
        )
        return result.scalar_one_or_none()

    async def get_by_family_for_update(self, family_id: UUID) -> ImpersonationSession | None:
        result = await self._session.execute(
            select(ImpersonationSession)
            .where(ImpersonationSession.family_id == family_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        return result.scalar_one_or_none()

    async def close_for_targets(
        self, target_user_ids: list[UUID], now: datetime, end_reason: str
    ) -> None:
        await self._session.execute(
            update(ImpersonationSession)
            .where(
                ImpersonationSession.target_user_id.in_(target_user_ids),
                ImpersonationSession.ended_at.is_(None),
            )
            .values(ended_at=now, end_reason=end_reason)
            .execution_options(synchronize_session=False)
        )

    async def expire_due(self, now: datetime, limit: int) -> list[tuple[UUID, UUID, UUID, UUID]]:
        """Close up to `limit` due sessions. Returns (id, family_id, admin_id, target_id).

        SKIP LOCKED keeps the sweeper from waiting on a session an exit request holds.
        """
        due = (
            select(ImpersonationSession.id)
            .where(ImpersonationSession.ended_at.is_(None), ImpersonationSession.expires_at <= now)
            .order_by(ImpersonationSession.expires_at)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        result = await self._session.execute(
            update(ImpersonationSession)
            .where(ImpersonationSession.id.in_(due))
            .values(ended_at=now, end_reason="expired")
            .returning(
                ImpersonationSession.id,
                ImpersonationSession.family_id,
                ImpersonationSession.admin_user_id,
                ImpersonationSession.target_user_id,
            )
            .execution_options(synchronize_session=False)
        )
        return [(row[0], row[1], row[2], row[3]) for row in result.all()]
```

`src/services/impersonation.py`:

```python
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID, uuid4, uuid7

from src.core.context import RequestContext
from src.core.errors import DomainError, ErrorCode
from src.core.ports import Clock
from src.db.session import UnitOfWork
from src.models.enums import Role, UserStatus
from src.models.identity import ImpersonationSession
from src.repositories.impersonation import ImpersonationRepository
from src.repositories.users import UserRepository
from src.services.audit import AuditService
from src.services.sessions import IssuedTokens, SessionService
from src.services.tenancy import TenantContextService


@dataclass(frozen=True)
class ImpersonationStarted:
    session_id: UUID
    target_user_id: UUID
    expires_at: datetime
    tokens: IssuedTokens


class ImpersonationService:
    """Admin acts as another user. Every action goes through the audited `act` token (R-01)."""

    def __init__(
        self,
        *,
        uow: UnitOfWork,
        users: UserRepository,
        impersonations: ImpersonationRepository,
        sessions: SessionService,
        tenancy: TenantContextService,
        audit: AuditService,
        clock: Clock,
        ttl: timedelta,
    ) -> None:
        self._uow = uow
        self._users = users
        self._impersonations = impersonations
        self._sessions = sessions
        self._tenancy = tenancy
        self._audit = audit
        self._clock = clock
        self._ttl = ttl

    async def start(
        self, *, admin_id: UUID, target_id: UUID, reason: str, ctx: RequestContext
    ) -> ImpersonationStarted:
        """Check order is fixed by R-04: 404, super_admin 403, then status 409."""
        async with self._uow.begin():
            target = await self._users.get_by_id(target_id)
            if target is None:
                raise DomainError(ErrorCode.NOT_FOUND, "User not found.")
            if target.role is Role.SUPER_ADMIN:
                raise DomainError(ErrorCode.CANNOT_IMPERSONATE_ADMIN, "Cannot impersonate an admin.")
            if target.status is not UserStatus.ACTIVE:
                raise DomainError(ErrorCode.TARGET_NOT_ACTIVE, "Target user is not active.")
            now = self._clock.now()
            expires_at = now + self._ttl
            family_id = uuid4()
            trainer_id = await self._tenancy.default_trainer_id(target)
            tokens = await self._sessions.issue_pair(
                target,
                trainer_id=trainer_id,
                ctx=ctx,
                family_id=family_id,
                act_user_id=admin_id,
                expires_at=expires_at,
            )
            session_id = uuid7()
            self._impersonations.add(
                ImpersonationSession(
                    id=session_id,
                    admin_user_id=admin_id,
                    target_user_id=target.id,
                    family_id=family_id,
                    reason=reason,
                    started_at=now,
                    expires_at=expires_at,
                )
            )
            self._audit.record(
                "impersonation.started",
                actor_user_id=admin_id,
                target_type="user",
                target_id=target.id,
                metadata={"session_id": str(session_id)},
                ctx=ctx,
            )
        return ImpersonationStarted(session_id, target.id, expires_at, tokens)

    async def exit(self, *, family_id: UUID, ctx: RequestContext) -> None:
        async with self._uow.begin():
            row = await self._impersonations.get_by_family_for_update(family_id)
            now = self._clock.now()
            if row is None or row.ended_at is not None or row.expires_at <= now:
                raise DomainError(ErrorCode.IMPERSONATION_EXPIRED, "Impersonation session ended.")
            row.ended_at = now
            row.end_reason = "exit"
            await self._sessions.revoke_family(family_id)
            self._audit.record(
                "impersonation.ended",
                actor_user_id=row.admin_user_id,
                target_type="user",
                target_id=row.target_user_id,
                metadata={"session_id": str(row.id)},
                ctx=ctx,
            )
```

`src/services/factory.py`: refactor the `SessionService` construction out of `auth()` into `_sessions(refresh_tokens, audit)` hmm; simplest: add a private method and reuse.

```python
    def impersonation(self) -> ImpersonationService:
        return ImpersonationService(
            uow=self._uow(),
            users=UserRepository(self._session),
            impersonations=ImpersonationRepository(self._session),
            sessions=self._session_service(),
            tenancy=TenantContextService(TenancyRepository(self._session)),
            audit=self._audit(),
            clock=self._deps.clock,
            ttl=self._deps.settings.impersonation_ttl,
        )

    def _session_service(self) -> SessionService:
        deps = self._deps
        return SessionService(
            tokens=RefreshTokenRepository(self._session),
            audit=self._audit(),
            codec=deps.codec,
            clock=deps.clock,
            refresh_ttl=deps.settings.refresh_ttl,
            grace=timedelta(seconds=deps.settings.refresh_grace_seconds),
        )
```

and in `auth()` replace the inline `SessionService(...)` with `sessions = self._session_service()` (keep `refresh_tokens = RefreshTokenRepository(self._session)` for the `AuthService` argument). Add imports for `ImpersonationRepository`, `ImpersonationService`.

**Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/integration/test_impersonation_service.py tests/integration/test_factories.py -q`
Expected: PASS

**Step 5: Commit**

```bash
git add src tests
git commit -m "feat(impersonation): add session repository and service with active-target guard (TASK-003, R-04)"
```

---

### Task 6: `get_principal` checks the impersonation session; `require_admin` (R-01, D-03)

**Files:**
- Modify: `src/api/deps.py`
- Test: `tests/e2e/test_principal_deps.py` (rewrite one test, add three)

**Step 1: Write the failing tests**

In `tests/e2e/test_principal_deps.py` replace `test__principal__token_with_act_claim_is_rejected_until_p3` with the version below, and add the others. The `probe` fixture in that file already serves `/probe/gated`; reuse it. Add a gated-admin probe route next to the existing ones in the probe app builder: `@probe_app.get("/probe/admin") async def admin_route(_: Annotated[Principal, Depends(require_admin)]) -> dict[str, str]: return {"ok": "yes"}` (import `require_admin` from `src.api.deps`). Add the builder `builder: ServiceBuilder` fixture parameter where needed.

```python
async def test__principal__act_token_without_an_open_session_is_expired(
    probe: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, codec: AccessTokenCodec
) -> None:
    user = await create_user(db_session, hasher)
    token = codec.issue(
        user_id=user.id, role=Role.PLAYER, trainer_id=None, family_id=uuid4(), act=uuid4()
    )

    response = await probe.get("/probe/gated", headers=bearer(token))

    assert (response.status_code, response.json()["error_code"]) == (
        HTTPStatus.UNAUTHORIZED,
        ErrorCode.IMPERSONATION_EXPIRED,
    )


async def test__principal__act_token_with_open_session_carries_act(
    probe: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, builder: ServiceBuilder
) -> None:
    admin = await create_admin(db_session, hasher)
    target = await create_user(db_session, hasher, email="player@example.com")
    started = await builder.impersonation().start(
        admin_id=admin.id, target_id=target.id, reason="support ticket", ctx=make_ctx()
    )

    response = await probe.get("/probe/gated", headers=bearer(started.tokens.access_token))

    assert response.status_code == HTTPStatus.OK


async def test__principal__session_past_expires_at_is_expired_even_with_a_valid_jwt(
    probe: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    builder: ServiceBuilder,
    clock: FrozenClock,
) -> None:
    admin = await create_admin(db_session, hasher)
    target = await create_user(db_session, hasher, email="player@example.com")
    started = await builder.impersonation().start(
        admin_id=admin.id, target_id=target.id, reason="support ticket", ctx=make_ctx()
    )
    async with db_session.begin():
        await db_session.execute(
            update(ImpersonationSession).values(expires_at=clock.now() - timedelta(seconds=1))
        )

    response = await probe.get("/probe/gated", headers=bearer(started.tokens.access_token))

    assert response.json()["error_code"] == ErrorCode.IMPERSONATION_EXPIRED


async def test__principal__target_deactivated_mid_session_is_unauthenticated(
    probe: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, builder: ServiceBuilder
) -> None:
    admin = await create_admin(db_session, hasher)
    target = await create_user(db_session, hasher, email="player@example.com")
    started = await builder.impersonation().start(
        admin_id=admin.id, target_id=target.id, reason="support ticket", ctx=make_ctx()
    )
    async with db_session.begin():
        await db_session.execute(update(User).values(status=UserStatus.INACTIVE).where(User.id == target.id))

    response = await probe.get("/probe/gated", headers=bearer(started.tokens.access_token))

    assert response.json()["error_code"] == ErrorCode.UNAUTHENTICATED


async def test__require_admin__impersonated_principal_gets_impersonation_forbidden(
    probe: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, builder: ServiceBuilder
) -> None:
    admin = await create_admin(db_session, hasher)
    target = await create_user(db_session, hasher, email="player@example.com")
    started = await builder.impersonation().start(
        admin_id=admin.id, target_id=target.id, reason="support ticket", ctx=make_ctx()
    )

    response = await probe.get("/probe/admin", headers=bearer(started.tokens.access_token))

    assert (response.status_code, response.json()["error_code"]) == (
        HTTPStatus.FORBIDDEN,
        ErrorCode.IMPERSONATION_FORBIDDEN,
    )


async def test__require_admin__plain_player_gets_forbidden_and_admin_passes(
    probe: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, codec: AccessTokenCodec
) -> None:
    admin = await create_admin(db_session, hasher)
    player = await create_user(db_session, hasher, email="player@example.com")

    as_player = await probe.get(
        "/probe/admin",
        headers=bearer(codec.issue(user_id=player.id, role=Role.PLAYER, trainer_id=None, family_id=uuid4())),
    )
    as_admin = await probe.get(
        "/probe/admin",
        headers=bearer(codec.issue(user_id=admin.id, role=Role.SUPER_ADMIN, trainer_id=None, family_id=uuid4())),
    )

    assert (as_player.json()["error_code"], as_admin.status_code) == (
        ErrorCode.FORBIDDEN,
        HTTPStatus.OK,
    )
```

Add the needed imports (`update`, `timedelta`, `ImpersonationSession`, `User`, `UserStatus`, `ServiceBuilder`, `FrozenClock`, `create_admin`, `make_ctx`).

**Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/e2e/test_principal_deps.py -q`
Expected: FAIL (`act` token still returns `UNAUTHENTICATED`; `require_admin` ImportError).

**Step 3: Write minimal implementation**

`src/api/deps.py`: imports `from src.core.security import AccessClaims, hmac_hash` and `from src.repositories.impersonation import ImpersonationRepository`.

In `get_principal`, delete the two lines `if claims.act is not None: raise _unauthenticated()  # impersonation arrives in P3 ...` and, after the status/role check and before the rate limiter, add:

```python
    if claims.act is not None:
        await _require_open_impersonation(state, session, claims, claims.act)
```

Replace `require_super_admin_scope` and add `require_admin`:

```python
async def require_admin(
    principal: Annotated[Principal, Depends(get_gated_principal)],
) -> Principal:
    """`act` is checked first: an impersonated token never has role super_admin (TASK-003 D-03)."""
    if principal.act is not None:
        raise DomainError(
            ErrorCode.IMPERSONATION_FORBIDDEN, "Not available while impersonating."
        )
    if principal.role is not Role.SUPER_ADMIN:
        raise DomainError(ErrorCode.FORBIDDEN, "Operation not permitted.")
    return principal


async def require_super_admin_scope(
    _: Annotated[Principal, Depends(require_admin)],
) -> SuperAdminScope:
    return SuperAdminScope()
```

At the bottom, before `_unauthenticated`:

```python
async def _require_open_impersonation(
    state: AppState, session: AsyncSession, claims: AccessClaims, admin_id: UUID
) -> None:
    """Closed, expired or foreign session -> 401 IMPERSONATION_EXPIRED (spec catalogue)."""
    async with session.begin():
        row = await ImpersonationRepository(session).get_open(
            family_id=claims.family_id,
            admin_user_id=admin_id,
            target_user_id=claims.user_id,
            now=state.clock.now(),
        )
    if row is None:
        raise DomainError(ErrorCode.IMPERSONATION_EXPIRED, "Impersonation session ended.")
```

Also add `get_impersonation_service` and `AdminDep` later in providers (Task 8). `Principal.act` is already populated from `claims.act`.

**Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/e2e -q`
Expected: PASS (`tests/e2e/test_me_routes.py` still green: `impersonated_by` stays `None` for normal tokens).

**Step 5: Commit**

```bash
git add src/api/deps.py tests
git commit -m "feat(auth): validate impersonation session per request and add require_admin (TASK-003, R-01)"
```

---

### Task 7: Fail-closed per-request audit middleware and `X-Impersonated-By`

**Files:**
- Create: `src/api/impersonation.py`
- Modify: `src/api/errors.py` (public `domain_error_response`), `src/main.py`
- Test: `tests/e2e/test_impersonation_audit.py`

**Step 1: Write the failing tests**

```python
from http import HTTPStatus

from httpx import AsyncClient
from pytest import mark
from pytest_mock import MockerFixture
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.errors import ErrorCode
from src.core.security import AccessTokenCodec, PasswordHasher
from src.models.audit import AuditLog
from src.models.enums import Role
from src.services.factory import ServiceBuilder
from tests.e2e.conftest import bearer
from tests.helpers import create_admin, create_user, make_ctx, read

pytestmark = mark.integration

_ME = "/api/v1/me"


async def _audit_rows(session: AsyncSession) -> list[AuditLog]:
    async def query(inner: AsyncSession) -> list[AuditLog]:
        statement = select(AuditLog).where(AuditLog.action == "impersonation.request")
        return list((await inner.execute(statement)).scalars())

    return await read(session, query)


async def test__impersonation_audit__request_is_audited_before_handler_and_header_is_set(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, builder: ServiceBuilder
) -> None:
    admin = await create_admin(db_session, hasher)
    target = await create_user(db_session, hasher, email="player@example.com")
    started = await builder.impersonation().start(
        admin_id=admin.id, target_id=target.id, reason="support ticket", ctx=make_ctx()
    )

    response = await client.get(_ME, headers=bearer(started.tokens.access_token))

    rows = await _audit_rows(db_session)
    assert response.status_code == HTTPStatus.OK
    assert response.headers["X-Impersonated-By"] == str(admin.id)
    assert response.json()["impersonated_by"] == str(admin.id)
    assert [(r.actor_user_id, r.act_user_id, r.target_id, r.metadata_) for r in rows] == [
        (target.id, admin.id, target.id, {"method": "GET", "path": _ME})
    ]


async def test__impersonation_audit__plain_token_is_not_audited_and_has_no_header(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, codec: AccessTokenCodec
) -> None:
    from uuid import uuid4

    user = await create_user(db_session, hasher)
    token = codec.issue(user_id=user.id, role=Role.PLAYER, trainer_id=None, family_id=uuid4())

    response = await client.get(_ME, headers=bearer(token))

    assert "X-Impersonated-By" not in response.headers
    assert await _audit_rows(db_session) == []


async def test__impersonation_audit__forged_token_is_not_audited(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    response = await client.get(_ME, headers=bearer("not-a-jwt"))

    assert response.status_code == HTTPStatus.UNAUTHORIZED
    assert await _audit_rows(db_session) == []


async def test__impersonation_audit__write_failure_returns_503_and_skips_handler(
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    builder: ServiceBuilder,
    mocker: MockerFixture,
) -> None:
    admin = await create_admin(db_session, hasher)
    target = await create_user(db_session, hasher, email="player@example.com")
    started = await builder.impersonation().start(
        admin_id=admin.id, target_id=target.id, reason="support ticket", ctx=make_ctx()
    )
    mocker.patch("src.api.impersonation.AuditService.record", side_effect=SQLAlchemyError("down"))
    handler = mocker.patch("src.api.v1.me.routes.ProfileService.get_me", create=True)

    response = await client.get(_ME, headers=bearer(started.tokens.access_token))

    assert response.status_code == HTTPStatus.SERVICE_UNAVAILABLE
    assert response.json()["error_code"] == ErrorCode.AUDIT_UNAVAILABLE
    handler.assert_not_called()
```

(`from uuid import uuid4` belongs in the import block. The `handler` patch is a tripwire only; if `src.api.v1.me.routes` does not expose that name, drop the `handler` lines. The 503 plus the absence of `X-Impersonated-By` is the assertion that matters.)

**Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/e2e/test_impersonation_audit.py -q`
Expected: FAIL (no header, no audit rows).

**Step 3: Write minimal implementation**

`src/api/errors.py`: extract the body of `_handle_domain_error` into a public function and call it:

```python
def domain_error_response(request: Request, exc: DomainError) -> JSONResponse:
    details: list[ErrorDetail] | dict[str, str] | None
    if exc.details is None:
        details = None
    elif isinstance(exc.details, dict):
        details = dict(exc.details)
    else:
        details = [_to_detail(item) for item in exc.details if isinstance(item, ErrorDetailData)]
    return _render(request, exc.status, exc.code, exc.message, details, exc.headers)


async def _handle_domain_error(request: Request, exc: Exception) -> JSONResponse:
    if not isinstance(exc, DomainError):
        raise exc
    return domain_error_response(request, exc)
```

`src/api/impersonation.py`:

```python
from fastapi import Request, Response
from sqlalchemy.exc import SQLAlchemyError
from starlette.middleware.base import RequestResponseEndpoint
from structlog import get_logger

from src.api.deps import get_request_context
from src.api.errors import domain_error_response
from src.api.state import AppState
from src.core.errors import DomainError, ErrorCode
from src.core.security import AccessClaims
from src.repositories.audit import AuditRepository
from src.services.audit import AuditService

IMPERSONATED_BY_HEADER = "X-Impersonated-By"
_logger = get_logger(__name__)


async def impersonation_audit_middleware(
    request: Request, call_next: RequestResponseEndpoint
) -> Response:
    """Fail-closed (architect section 3): no audit row, no handler.

    The token is decoded here without any DB read. Whether the session is still open is the
    job of `get_principal`; a request on a closed session is audited and then rejected.
    """
    state: AppState = request.app.state.app_state
    claims = _impersonation_claims(request, state)
    if claims is None or claims.act is None:
        return await call_next(request)
    try:
        await _record_request(request, state, claims, claims.act)
    except SQLAlchemyError as exc:
        _logger.error("impersonation.audit_failed", exc_info=exc)
        return domain_error_response(
            request, DomainError(ErrorCode.AUDIT_UNAVAILABLE, "Audit is unavailable.")
        )
    response = await call_next(request)
    response.headers[IMPERSONATED_BY_HEADER] = str(claims.act)
    return response


def _impersonation_claims(request: Request, state: AppState) -> AccessClaims | None:
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not token:
        return None
    try:
        claims = state.codec.decode(token)
    except DomainError:
        return None  # the route dependency produces the 401
    return claims if claims.act is not None else None


async def _record_request(
    request: Request, state: AppState, claims: AccessClaims, admin_id: UUID
) -> None:
    ctx = get_request_context(request, state)
    async with state.session_factory() as session, session.begin():
        AuditService(AuditRepository(session), state.clock).record(
            "impersonation.request",
            actor_user_id=claims.user_id,
            act_user_id=admin_id,
            target_type="user",
            target_id=claims.user_id,
            metadata={"method": request.method, "path": request.url.path},
            ctx=ctx,
        )
```

Add `from uuid import UUID`. The path holds ids only (no query string, no body).

`src/main.py`: import and register **before** the request-id middleware so the request id is already set when it runs:

```python
    app.middleware("http")(impersonation_audit_middleware)
    app.middleware("http")(request_id_middleware)
```

**Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/e2e -q`
Expected: PASS

**Step 5: Commit**

```bash
git add src tests
git commit -m "feat(impersonation): fail-closed per-request audit middleware and X-Impersonated-By (TASK-003)"
```

---

### Task 8: `POST /admin/users/{id}/impersonate`, `POST /auth/impersonation/exit`, impersonated refresh

**Files:**
- Create: `src/api/v1/admin/__init__.py` (empty), `src/api/v1/admin/schemas.py`, `src/api/v1/admin/routes.py`
- Modify: `src/api/providers.py`, `src/api/v1/router.py`, `src/api/v1/auth/routes.py`, `src/services/auth.py` (guard), `src/services/factory.py` (`impersonations` into `AuthService`)
- Test: `tests/e2e/test_impersonation_routes.py`

**Step 1: Write the failing tests**

```python
from datetime import datetime, timedelta
from http import HTTPStatus
from uuid import uuid4

from httpx import AsyncClient
from pytest import mark
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.errors import ErrorCode
from src.core.security import AccessTokenCodec, PasswordHasher
from src.models.enums import UserStatus
from src.models.identity import User
from tests.e2e.conftest import bearer, login
from tests.fakes.clock import FrozenClock
from tests.helpers import create_admin, create_trainer, create_user

pytestmark = mark.integration

_IMPERSONATE = "/api/v1/admin/users/{user_id}/impersonate"
_EXIT = "/api/v1/auth/impersonation/exit"
_REASON = {"reason": "support ticket 4711"}


async def _admin_headers(client: AsyncClient) -> dict[str, str]:
    return bearer((await login(client, "admin@example.com"))["access_token"])


async def test__impersonate__returns_token_pair_with_act_and_session_fields(
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    codec: AccessTokenCodec,
    clock: FrozenClock,
) -> None:
    admin = await create_admin(db_session, hasher)
    target = await create_user(db_session, hasher, email="player@example.com")

    response = await client.post(
        _IMPERSONATE.format(user_id=target.id), json=_REASON, headers=await _admin_headers(client)
    )

    body = response.json()
    claims = codec.decode(body["access_token"])
    assert response.status_code == HTTPStatus.OK
    assert (claims.user_id, claims.act) == (target.id, admin.id)
    assert body["target_user_id"] == str(target.id)
    assert datetime.fromisoformat(body["expires_at"]) == clock.now() + timedelta(minutes=60)
    assert body["token_type"] == "bearer"


async def test__impersonate__then_me_then_exit_then_me_is_expired(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    admin = await create_admin(db_session, hasher)
    target = await create_user(db_session, hasher, email="player@example.com")
    started = (
        await client.post(
            _IMPERSONATE.format(user_id=target.id),
            json=_REASON,
            headers=await _admin_headers(client),
        )
    ).json()
    headers = bearer(started["access_token"])

    me = await client.get("/api/v1/me", headers=headers)
    exited = await client.post(_EXIT, headers=headers)
    after = await client.get("/api/v1/me", headers=headers)
    refresh = await client.post(
        "/api/v1/auth/refresh", json={"refresh_token": started["refresh_token"]}
    )

    assert (me.status_code, me.json()["impersonated_by"]) == (HTTPStatus.OK, str(admin.id))
    assert exited.status_code == HTTPStatus.NO_CONTENT
    assert after.json()["error_code"] == ErrorCode.IMPERSONATION_EXPIRED
    assert refresh.json()["error_code"] == ErrorCode.REFRESH_INVALID


async def test__impersonate__refresh_keeps_act_and_session_cap(
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    codec: AccessTokenCodec,
    clock: FrozenClock,
) -> None:
    admin = await create_admin(db_session, hasher)
    target = await create_user(db_session, hasher, email="player@example.com")
    started = (
        await client.post(
            _IMPERSONATE.format(user_id=target.id),
            json=_REASON,
            headers=await _admin_headers(client),
        )
    ).json()
    clock.advance(timedelta(minutes=50))

    refreshed = await client.post(
        "/api/v1/auth/refresh", json={"refresh_token": started["refresh_token"]}
    )

    claims = codec.decode(refreshed.json()["access_token"])
    assert refreshed.status_code == HTTPStatus.OK
    assert claims.act == admin.id
    assert claims.expires_at == clock.now() + timedelta(minutes=10)  # capped at session end
    assert refreshed.json()["expires_in"] == 600


async def test__impersonate__refresh_fails_when_the_admin_was_deactivated(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    admin = await create_admin(db_session, hasher)
    target = await create_user(db_session, hasher, email="player@example.com")
    started = (
        await client.post(
            _IMPERSONATE.format(user_id=target.id),
            json=_REASON,
            headers=await _admin_headers(client),
        )
    ).json()
    async with db_session.begin():
        await db_session.execute(
            update(User).where(User.id == admin.id).values(status=UserStatus.INACTIVE)
        )

    refresh = await client.post(
        "/api/v1/auth/refresh", json={"refresh_token": started["refresh_token"]}
    )

    assert refresh.json()["error_code"] == ErrorCode.REFRESH_INVALID


@mark.parametrize(
    ("status", "role_is_admin", "expected_status", "expected_code"),
    [
        (UserStatus.PENDING, False, HTTPStatus.CONFLICT, ErrorCode.TARGET_NOT_ACTIVE),
        (UserStatus.INACTIVE, False, HTTPStatus.CONFLICT, ErrorCode.TARGET_NOT_ACTIVE),
        (UserStatus.DELETED, False, HTTPStatus.CONFLICT, ErrorCode.TARGET_NOT_ACTIVE),
        (UserStatus.ACTIVE, True, HTTPStatus.FORBIDDEN, ErrorCode.CANNOT_IMPERSONATE_ADMIN),
    ],
)
async def test__impersonate__rejected_targets(
    status: UserStatus,
    role_is_admin: bool,
    expected_status: HTTPStatus,
    expected_code: ErrorCode,
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
) -> None:
    await create_admin(db_session, hasher)
    if role_is_admin:
        target = await create_admin(db_session, hasher, email="admin2@example.com")
    else:
        target = await create_user(db_session, hasher, email="t@example.com", status=status)

    response = await client.post(
        _IMPERSONATE.format(user_id=target.id), json=_REASON, headers=await _admin_headers(client)
    )

    assert (response.status_code, response.json()["error_code"]) == (expected_status, expected_code)


async def test__impersonate__unknown_target_404_short_reason_422_non_admin_403(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    await create_admin(db_session, hasher)
    await create_trainer(db_session, hasher)
    target = await create_user(db_session, hasher, email="player@example.com")
    admin_headers = await _admin_headers(client)
    trainer_headers = bearer((await login(client, "trainer@example.com"))["access_token"])

    unknown = await client.post(
        _IMPERSONATE.format(user_id=uuid4()), json=_REASON, headers=admin_headers
    )
    short = await client.post(
        _IMPERSONATE.format(user_id=target.id), json={"reason": "abc"}, headers=admin_headers
    )
    forbidden = await client.post(
        _IMPERSONATE.format(user_id=target.id), json=_REASON, headers=trainer_headers
    )

    assert (unknown.status_code, short.status_code, forbidden.status_code) == (
        HTTPStatus.NOT_FOUND,
        HTTPStatus.UNPROCESSABLE_ENTITY,
        HTTPStatus.FORBIDDEN,
    )


async def test__impersonate__already_impersonating_is_impersonation_forbidden(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    await create_admin(db_session, hasher)
    first = await create_user(db_session, hasher, email="a@example.com")
    second = await create_user(db_session, hasher, email="b@example.com")
    started = (
        await client.post(
            _IMPERSONATE.format(user_id=first.id), json=_REASON, headers=await _admin_headers(client)
        )
    ).json()

    response = await client.post(
        _IMPERSONATE.format(user_id=second.id),
        json=_REASON,
        headers=bearer(started["access_token"]),
    )

    assert (response.status_code, response.json()["error_code"]) == (
        HTTPStatus.FORBIDDEN,
        ErrorCode.IMPERSONATION_FORBIDDEN,
    )


async def test__exit__token_without_act_is_forbidden(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    await create_admin(db_session, hasher)

    response = await client.post(_EXIT, headers=await _admin_headers(client))

    assert (response.status_code, response.json()["error_code"]) == (
        HTTPStatus.FORBIDDEN,
        ErrorCode.FORBIDDEN,
    )
```

Check that `FrozenClock` exposes `advance(...)`: `grep -n "def " tests/fakes/clock.py`. If its method has another name, use it.

**Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/e2e/test_impersonation_routes.py -q`
Expected: FAIL with 404 on `/admin/users/{id}/impersonate`.

**Step 3: Write minimal implementation**

`src/api/v1/admin/schemas.py` (first part; later tasks append):

```python
from datetime import datetime
from uuid import UUID

from pydantic import Field

from src.api.v1.auth.schemas import TokenPair, to_token_pair
from src.api.v1.common.schemas import StrictRequest
from src.services.impersonation import ImpersonationStarted


class ImpersonateRequest(StrictRequest):
    reason: str = Field(min_length=5, max_length=500)


class ImpersonationResponse(TokenPair):
    session_id: UUID
    expires_at: datetime
    target_user_id: UUID


def to_impersonation_response(started: ImpersonationStarted) -> ImpersonationResponse:
    pair = to_token_pair(started.tokens)
    return ImpersonationResponse(
        **pair.model_dump(),
        session_id=started.session_id,
        expires_at=started.expires_at,
        target_user_id=started.target_user_id,
    )
```

`src/api/providers.py`: add

```python
async def get_impersonation_service(builder: BuilderDep) -> ImpersonationService:
    return builder.impersonation()
```

`src/api/v1/admin/routes.py`:

```python
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends

from src.api.deps import Principal, RequestContextDep, require_admin
from src.api.providers import get_impersonation_service
from src.api.v1.admin.schemas import (
    ImpersonateRequest,
    ImpersonationResponse,
    to_impersonation_response,
)
from src.api.v1.common.responses import error_responses
from src.core.errors import ErrorCode
from src.services.impersonation import ImpersonationService

router = APIRouter(prefix="/admin", tags=["admin"])

_AdminDep = Annotated[Principal, Depends(require_admin)]


@router.post(
    "/users/{user_id}/impersonate",
    response_model=ImpersonationResponse,
    summary="Start an impersonation session",
    operation_id="admin_impersonate_user",
    responses=error_responses(
        ErrorCode.UNAUTHENTICATED,
        ErrorCode.FORBIDDEN,
        ErrorCode.IMPERSONATION_FORBIDDEN,
        ErrorCode.CANNOT_IMPERSONATE_ADMIN,
        ErrorCode.NOT_FOUND,
        ErrorCode.TARGET_NOT_ACTIVE,
        ErrorCode.VALIDATION_ERROR,
    ),
)
async def impersonate_user(
    user_id: UUID,
    body: ImpersonateRequest,
    admin: _AdminDep,
    ctx: RequestContextDep,
    service: Annotated[ImpersonationService, Depends(get_impersonation_service)],
) -> ImpersonationResponse:
    started = await service.start(
        admin_id=admin.user_id, target_id=user_id, reason=body.reason, ctx=ctx
    )
    return to_impersonation_response(started)
```

`src/api/v1/router.py`: `from src.api.v1.admin.routes import router as admin_router` and `api_router.include_router(admin_router)`.

`src/api/v1/auth/routes.py`: add (imports `get_impersonation_service`, `ImpersonationService`, `DomainError`)

```python
@router.post(
    "/impersonation/exit",
    status_code=HTTPStatus.NO_CONTENT,
    response_class=Response,
    summary="End the impersonation session",
    operation_id="auth_impersonation_exit",
    responses=error_responses(ErrorCode.UNAUTHENTICATED, ErrorCode.FORBIDDEN, ErrorCode.IMPERSONATION_EXPIRED),
)
async def exit_impersonation(
    principal: Annotated[Principal, Depends(get_principal)],  # ungated: exit must always work
    ctx: RequestContextDep,
    service: Annotated[ImpersonationService, Depends(get_impersonation_service)],
) -> Response:
    if principal.act is None:
        raise DomainError(ErrorCode.FORBIDDEN, "Not an impersonation session.")
    await service.exit(family_id=principal.family_id, ctx=ctx)
    return Response(status_code=HTTPStatus.NO_CONTENT)
```

`src/services/auth.py`: constructor gains `impersonations: ImpersonationRepository` (stored as `self._impersonations`); extend the refresh guard:

```python
    async def _may_refresh(self, token: RefreshToken) -> bool:
        """Checked before a token is consumed, so a refused refresh leaves it usable."""
        user = await self._users.get_by_id(token.user_id)
        if (
            user is None
            or user.status is not UserStatus.ACTIVE
            or not await self._tenancy.is_valid(user, token.trainer_id)
        ):
            return False
        if token.act_user_id is None:
            return True
        session = await self._impersonations.get_open(
            family_id=token.family_id,
            admin_user_id=token.act_user_id,
            target_user_id=token.user_id,
            now=self._clock.now(),
        )
        return session is not None
```

`src/services/factory.py` `auth()`: pass `impersonations=ImpersonationRepository(self._session)`.

**Step 4: Run tests to verify they pass**

Run: `uv run pytest tests -q`
Expected: PASS

**Step 5: Commit**

```bash
git add src tests
git commit -m "feat(admin): add impersonate and exit endpoints, impersonated refresh (TASK-003, R-04)"
```

---

### Task 9: Directory, detail and PATCH (`GET /admin/users`, `GET|PATCH /admin/users/{id}`)

**Files:**
- Create: `src/repositories/admin.py`, `src/services/admin.py`
- Modify: `src/api/v1/common/schemas.py` (shared `known_timezone`), `src/api/v1/me/schemas.py` (use it), `src/api/v1/admin/schemas.py`, `src/api/v1/admin/routes.py`, `src/api/providers.py`, `src/services/factory.py`
- Test: `tests/unit/test_admin_helpers.py`, `tests/e2e/test_admin_routes.py`

**Step 1: Write the failing tests**

`tests/unit/test_admin_helpers.py`:

```python
from src.repositories.admin import like_pattern


def test__like_pattern__escapes_wildcards_and_wraps() -> None:
    assert like_pattern("50%_a\\b") == "%50\\%\\_a\\\\b%"
```

`tests/e2e/test_admin_routes.py`:

```python
from datetime import timedelta
from http import HTTPStatus
from uuid import uuid4

from httpx import AsyncClient
from pytest import mark
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.errors import ErrorCode
from src.core.security import PasswordHasher
from src.models.audit import AuditLog
from src.models.enums import Role, UserStatus
from src.models.identity import Profile
from tests.e2e.conftest import bearer, login
from tests.fakes.clock import FrozenClock
from tests.helpers import (
    create_admin,
    create_coach,
    create_player_profile,
    create_trainer,
    create_user,
    link_player,
    read,
)

pytestmark = mark.integration

_USERS = "/api/v1/admin/users"


async def _admin(client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher) -> dict[str, str]:
    await create_admin(db_session, hasher)
    return bearer((await login(client, "admin@example.com"))["access_token"])


async def test__admin_users__requires_admin_role_and_authentication(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    await create_trainer(db_session, hasher)
    trainer_headers = bearer((await login(client, "trainer@example.com"))["access_token"])

    anonymous = await client.get(_USERS)
    as_trainer = await client.get(_USERS, headers=trainer_headers)

    assert (anonymous.status_code, as_trainer.status_code, as_trainer.json()["error_code"]) == (
        HTTPStatus.UNAUTHORIZED,
        HTTPStatus.FORBIDDEN,
        ErrorCode.FORBIDDEN,
    )


async def test__admin_users__impersonated_principal_gets_impersonation_forbidden(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    headers = await _admin(client, db_session, hasher)
    target = await create_user(db_session, hasher, email="player@example.com")
    started = (
        await client.post(
            f"{_USERS}/{target.id}/impersonate", json={"reason": "support ticket"}, headers=headers
        )
    ).json()

    response = await client.get(_USERS, headers=bearer(started["access_token"]))

    assert (response.status_code, response.json()["error_code"]) == (
        HTTPStatus.FORBIDDEN,
        ErrorCode.IMPERSONATION_FORBIDDEN,
    )


async def test__admin_users__filters_by_role_status_and_query(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    headers = await _admin(client, db_session, hasher)
    await create_trainer(db_session, hasher)
    await create_user(db_session, hasher, email="anna.smith@example.com")
    await create_user(
        db_session, hasher, email="old@example.com", status=UserStatus.INACTIVE
    )

    by_role = await client.get(_USERS, params={"role": "trainer"}, headers=headers)
    by_status = await client.get(_USERS, params={"status": "inactive"}, headers=headers)
    by_query = await client.get(_USERS, params={"query": "smith"}, headers=headers)

    assert [item["email"] for item in by_role.json()["items"]] == ["trainer@example.com"]
    assert [item["email"] for item in by_status.json()["items"]] == ["old@example.com"]
    assert [item["email"] for item in by_query.json()["items"]] == ["anna.smith@example.com"]


async def test__admin_users__query_matches_names_and_treats_percent_literally(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    headers = await _admin(client, db_session, hasher)
    user = await create_user(db_session, hasher, email="x@example.com")
    async with db_session.begin():
        profile = await db_session.get(Profile, user.id)
        assert profile is not None
        profile.first_name, profile.last_name = "Zoltan", "Kovacs"

    by_name = await client.get(_USERS, params={"query": "zoltan kov"}, headers=headers)
    wildcard = await client.get(_USERS, params={"query": "%%"}, headers=headers)

    assert [item["email"] for item in by_name.json()["items"]] == ["x@example.com"]
    assert wildcard.json()["items"] == []


async def test__admin_users__filters_by_trainer_tenant(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, clock: FrozenClock
) -> None:
    headers = await _admin(client, db_session, hasher)
    trainer = await create_trainer(db_session, hasher)
    other = await create_trainer(db_session, hasher, email="other@example.com", slug="other")
    coach, _ = await create_coach(db_session, hasher, trainer)
    parent = await create_user(db_session, hasher, email="parent@example.com")
    kid = await create_player_profile(db_session, parent, is_dependent=True)
    await link_player(db_session, trainer, kid, linked_at=clock.now())
    await create_user(db_session, hasher, email="stranger@example.com")

    response = await client.get(_USERS, params={"trainer_id": str(trainer.id)}, headers=headers)
    other_response = await client.get(_USERS, params={"trainer_id": str(other.id)}, headers=headers)

    assert {item["email"] for item in response.json()["items"]} == {
        "trainer@example.com",
        coach.email,
        "parent@example.com",
    }
    assert [item["email"] for item in other_response.json()["items"]] == ["other@example.com"]


async def test__admin_users__paginates_with_a_keyset_cursor(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    headers = await _admin(client, db_session, hasher)
    for index in range(3):
        await create_user(db_session, hasher, email=f"user{index}@example.com")

    first = (await client.get(_USERS, params={"limit": 2}, headers=headers)).json()
    second = (
        await client.get(
            _USERS, params={"limit": 2, "cursor": first["next_cursor"]}, headers=headers
        )
    ).json()

    emails = [item["email"] for item in first["items"] + second["items"]]
    assert len(emails) == len(set(emails)) == 4  # admin + 3 users
    assert second["next_cursor"] is None


async def test__admin_users__rejects_short_query_and_bad_cursor(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    headers = await _admin(client, db_session, hasher)

    short = await client.get(_USERS, params={"query": "a"}, headers=headers)
    bad_cursor = await client.get(_USERS, params={"cursor": "zzz"}, headers=headers)

    assert (short.status_code, bad_cursor.status_code) == (
        HTTPStatus.UNPROCESSABLE_ENTITY,
        HTTPStatus.UNPROCESSABLE_ENTITY,
    )


async def test__admin_user_detail__returns_trainer_profile_and_404_for_unknown(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    headers = await _admin(client, db_session, hasher)
    trainer = await create_trainer(db_session, hasher)

    found = await client.get(f"{_USERS}/{trainer.id}", headers=headers)
    missing = await client.get(f"{_USERS}/{uuid4()}", headers=headers)

    assert found.json()["trainer_profile"] == {"business_name": "Acme Tennis", "slug": "acme"}
    assert found.json()["coach_profile"] is None
    assert missing.status_code == HTTPStatus.NOT_FOUND


async def test__admin_patch__updates_fields_and_audits_names_only(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    headers = await _admin(client, db_session, hasher)
    user = await create_user(db_session, hasher, email="x@example.com")

    response = await client.patch(
        f"{_USERS}/{user.id}",
        json={"first_name": "Marta", "phone": "+10000000000", "email_verified": True},
        headers=headers,
    )

    async def audit(session: AsyncSession) -> list[dict[str, str | None] | None]:
        rows = await session.execute(
            select(AuditLog.metadata_).where(AuditLog.action == "user.updated_by_admin")
        )
        return list(rows.scalars())

    body = response.json()
    assert (response.status_code, body["first_name"], body["phone"], body["email_verified"]) == (
        HTTPStatus.OK,
        "Marta",
        "+10000000000",
        True,
    )
    assert await read(db_session, audit) == [{"fields": "email_verified,first_name,phone"}]


async def test__admin_patch__null_for_required_field_and_unknown_field_are_422(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    headers = await _admin(client, db_session, hasher)
    user = await create_user(db_session, hasher, email="x@example.com")

    null_name = await client.patch(f"{_USERS}/{user.id}", json={"first_name": None}, headers=headers)
    role = await client.patch(f"{_USERS}/{user.id}", json={"role": "trainer"}, headers=headers)
    bad_zone = await client.patch(f"{_USERS}/{user.id}", json={"timezone": "Mars/Base"}, headers=headers)

    assert {null_name.status_code, role.status_code, bad_zone.status_code} == {
        HTTPStatus.UNPROCESSABLE_ENTITY
    }


async def test__admin_patch__erased_user_is_409(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    headers = await _admin(client, db_session, hasher)
    gone = await create_user(db_session, hasher, email="gone@example.com", status=UserStatus.DELETED)

    response = await client.patch(f"{_USERS}/{gone.id}", json={"first_name": "A"}, headers=headers)

    assert (response.status_code, response.json()["error_code"]) == (
        HTTPStatus.CONFLICT,
        ErrorCode.USER_ERASED,
    )
```

Remove unused imports (`timedelta`, `Role`) when writing the file.

**Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/unit/test_admin_helpers.py tests/e2e/test_admin_routes.py -q`
Expected: FAIL (`ImportError: like_pattern`; 404 on the routes).

**Step 3: Write minimal implementation**

`src/api/v1/common/schemas.py`: add (and export in `__all__`)

```python
def known_timezone(value: str) -> str:
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError("unknown IANA timezone") from exc
    return value
```

with `from zoneinfo import ZoneInfo, ZoneInfoNotFoundError`. In `src/api/v1/me/schemas.py` replace the body of `_known_timezone` by `return None if value is None else known_timezone(value)` and drop the zoneinfo import (this also removes the carry-over note about the unreachable branch only if you also delete the dead `None` check: the `mode="before"` validator already rejects `None`, so write `return known_timezone(value)` with `value: str`).

`src/repositories/admin.py`:

```python
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import Text, cast, literal_column, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from src.core.pagination import PageRequest
from src.models.enums import LinkStatus, Role, UserStatus
from src.models.identity import Profile, User
from src.models.profiles import CoachProfile, PlayerProfile, TrainerPlayerLink, TrainerProfile
from src.repositories.keyset import keyset_after

# These two expressions must stay identical to the index definitions in migration 0004,
# otherwise the planner cannot use ix_users_email_trgm / ix_profiles_full_name_trgm.
_EMAIL_TEXT = cast(User.email, Text)
_FULL_NAME = Profile.first_name + literal_column("' '") + Profile.last_name


@dataclass(frozen=True)
class UserFilter:
    role: Role | None = None
    status: UserStatus | None = None
    trainer_id: UUID | None = None
    query: str | None = None


class AdminRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    def add_trainer_profile(self, row: TrainerProfile) -> None:
        self._session.add(row)

    async def flush(self) -> None:
        await self._session.flush()

    async def list_users(
        self, user_filter: UserFilter, page: PageRequest
    ) -> list[tuple[User, Profile]]:
        statement = (
            select(User, Profile)
            .join(Profile, Profile.user_id == User.id)
            .where(keyset_after(User.created_at, User.id, page.after))
            .order_by(User.created_at, User.id)
            .limit(page.fetch_size)
        )
        if user_filter.role is not None:
            statement = statement.where(User.role == user_filter.role)
        if user_filter.status is not None:
            statement = statement.where(User.status == user_filter.status)
        if user_filter.trainer_id is not None:
            statement = statement.where(_in_tenant(user_filter.trainer_id))
        if user_filter.query is not None:
            pattern = like_pattern(user_filter.query)
            statement = statement.where(
                or_(
                    _EMAIL_TEXT.ilike(pattern, escape="\\"),
                    _FULL_NAME.ilike(pattern, escape="\\"),
                )
            )
        result = await self._session.execute(statement)
        return [(row[0], row[1]) for row in result.all()]

    async def trainer_profile(self, user_id: UUID) -> TrainerProfile | None:
        return await self._session.get(TrainerProfile, user_id)

    async def coach_profile(self, user_id: UUID) -> CoachProfile | None:
        result = await self._session.execute(
            select(CoachProfile)
            .where(CoachProfile.user_id == user_id)
            .order_by(CoachProfile.is_active.desc(), CoachProfile.joined_at.desc())
            .limit(1)
        )
        return result.scalar_one_or_none()


def like_pattern(query: str) -> str:
    """Escape LIKE wildcards: the admin typed a literal, not a pattern."""
    escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _in_tenant(trainer_id: UUID) -> ColumnElement[bool]:
    coach = (
        select(CoachProfile.id)
        .where(
            CoachProfile.user_id == User.id,
            CoachProfile.trainer_id == trainer_id,
            CoachProfile.is_active.is_(True),
        )
        .correlate(User)
        .exists()
    )
    player = (
        select(TrainerPlayerLink.id)
        .join(PlayerProfile, PlayerProfile.id == TrainerPlayerLink.player_profile_id)
        .where(
            TrainerPlayerLink.trainer_id == trainer_id,
            TrainerPlayerLink.status == LinkStatus.ACTIVE,
            or_(PlayerProfile.owner_user_id == User.id, PlayerProfile.login_user_id == User.id),
        )
        .correlate(User)
        .exists()
    )
    return or_(User.id == trainer_id, coach, player)
```

`src/services/admin.py` (this task introduces the final constructor; later tasks use the injected collaborators):

```python
from collections.abc import Mapping
from dataclasses import dataclass
from uuid import UUID

from src.core.config import Settings
from src.core.context import RequestContext
from src.core.errors import DomainError, ErrorCode
from src.core.pagination import Cursor, PageRequest, build_page
from src.core.ports import Clock
from src.core.rate_limit import RateLimiter
from src.core.security import PasswordHasher
from src.db.session import UnitOfWork
from src.models.enums import UserStatus
from src.models.identity import Profile, User
from src.models.profiles import CoachProfile, TrainerProfile
from src.repositories.admin import AdminRepository, UserFilter
from src.repositories.impersonation import ImpersonationRepository
from src.repositories.refresh_tokens import RefreshTokenRepository
from src.repositories.tenancy import TenancyRepository
from src.repositories.users import UserRepository
from src.services.audit import AuditService
from src.services.erasure import ErasureResult, ErasureService
from src.services.principal_cache import PrincipalCache
from src.services.token_issuer import OneTimeTokenIssuer

type PatchValue = str | bool | None
_USER_FIELDS = {"email_verified": "is_email_verified"}


@dataclass(frozen=True)
class AdminUserView:
    user: User
    profile: Profile
    trainer: TrainerProfile | None
    coach: CoachProfile | None


class AdminService:
    """Super-admin operations on the user directory. Every state change audits in its transaction."""

    def __init__(
        self,
        *,
        uow: UnitOfWork,
        users: UserRepository,
        admin: AdminRepository,
        refresh_tokens: RefreshTokenRepository,
        impersonations: ImpersonationRepository,
        tenancy: TenancyRepository,
        issuer: OneTimeTokenIssuer,
        audit: AuditService,
        limiter: RateLimiter,
        hasher: PasswordHasher,
        principal_cache: PrincipalCache,
        erasure: ErasureService,
        clock: Clock,
        settings: Settings,
    ) -> None:
        self._uow = uow
        self._users = users
        self._admin = admin
        self._refresh_tokens = refresh_tokens
        self._impersonations = impersonations
        self._tenancy = tenancy
        self._issuer = issuer
        self._audit = audit
        self._limiter = limiter
        self._hasher = hasher
        self._cache = principal_cache
        self._erasure = erasure
        self._clock = clock
        self._settings = settings

    async def list_users(
        self, user_filter: UserFilter, page: PageRequest
    ) -> tuple[list[tuple[User, Profile]], str | None]:
        async with self._uow.begin():
            rows = await self._admin.list_users(user_filter, page)
        return build_page(rows, page.limit, key=lambda row: Cursor(row[0].created_at, row[0].id))

    async def get_user(self, user_id: UUID) -> AdminUserView:
        async with self._uow.begin():
            user = await self._users.get_by_id(user_id)
            if user is None:
                raise _not_found()
            return await self._view(user)

    async def update_user(
        self,
        *,
        admin_id: UUID,
        user_id: UUID,
        changes: Mapping[str, PatchValue],
        ctx: RequestContext,
    ) -> AdminUserView:
        async with self._uow.begin():
            user = await self._users.get_for_update(user_id)
            if user is None:
                raise _not_found()
            if user.status is UserStatus.DELETED:
                raise DomainError(ErrorCode.USER_ERASED, "User was erased.")
            profile = await self._users.get_profile(user_id)
            if profile is None:
                raise _not_found()
            changed: list[str] = []
            for name, value in changes.items():
                holder, attribute = (user, _USER_FIELDS[name]) if name in _USER_FIELDS else (profile, name)
                if getattr(holder, attribute) != value:
                    setattr(holder, attribute, value)
                    changed.append(name)
            if changed:
                self._audit.record(
                    "user.updated_by_admin",
                    actor_user_id=admin_id,
                    target_type="user",
                    target_id=user_id,
                    metadata={"fields": ",".join(sorted(changed))},  # names only, never values
                    ctx=ctx,
                )
            view = await self._view(user)
        if "email_verified" in changed:
            await self._cache.invalidate(user_id)
        return view

    async def _view(self, user: User) -> AdminUserView:
        profile = await self._users.get_profile(user.id)
        if profile is None:
            raise _not_found()
        return AdminUserView(
            user=user,
            profile=profile,
            trainer=await self._admin.trainer_profile(user.id),
            coach=await self._admin.coach_profile(user.id),
        )

    async def erase(
        self, *, admin_id: UUID, user_id: UUID, reason: str | None, ctx: RequestContext
    ) -> ErasureResult:
        return await self._erasure.erase(
            admin_id=admin_id, target_id=user_id, reason=reason, ctx=ctx
        )


def _not_found() -> DomainError:
    return DomainError(ErrorCode.NOT_FOUND, "User not found.")
```

(The `erase` delegation and the `ErasureService` import are real here: Task 12 creates `src/services/erasure.py`. To keep this task green, create `src/services/erasure.py` now containing only the `ErasureResult` dataclass and an `ErasureService` class with the constructor from Task 12 and `erase` raising `NotImplementedError`. Task 12 fills it in.)

`src/services/erasure.py` stub for this task:

```python
from dataclasses import dataclass
from datetime import date, datetime
from uuid import UUID

from src.core.context import RequestContext


@dataclass(frozen=True)
class ErasureResult:
    user_id: UUID
    erased_at: datetime
    legal_retention_until: date
    erased_dependent_count: int


class ErasureService:
    async def erase(
        self, *, admin_id: UUID, target_id: UUID, reason: str | None, ctx: RequestContext
    ) -> ErasureResult:
        raise NotImplementedError  # Task 12
```

`src/services/factory.py`:

```python
    def admin(self) -> AdminService:
        deps = self._deps
        return AdminService(
            uow=self._uow(),
            users=UserRepository(self._session),
            admin=AdminRepository(self._session),
            refresh_tokens=RefreshTokenRepository(self._session),
            impersonations=ImpersonationRepository(self._session),
            tenancy=TenancyRepository(self._session),
            issuer=self._issuer(),
            audit=self._audit(),
            limiter=RateLimiter(deps.redis, deps.clock),
            hasher=deps.hasher,
            principal_cache=self._cache(),
            erasure=ErasureService(),
            clock=deps.clock,
            settings=deps.settings,
        )
```

`src/api/providers.py`: `get_admin_service` returning `builder.admin()`.

`src/api/v1/admin/schemas.py` (append):

```python
from pydantic import BaseModel, ValidationInfo, field_validator

from src.api.v1.common.schemas import Role, Timezone, UserStatus, known_timezone
from src.models.identity import Profile, User
from src.services.admin import AdminUserView

_NOT_NULLABLE = ("first_name", "last_name", "timezone", "email_verified")


class AdminUserSummary(BaseModel):
    id: UUID
    email: str  # str, not EmailStr: erased rows hold erase+<uuid>@invalid (plan D-09)
    role: Role
    status: UserStatus
    first_name: str
    last_name: str
    created_at: datetime
    last_login_at: datetime | None


class TrainerProfileBrief(BaseModel):
    business_name: str
    slug: str


class CoachProfileBrief(BaseModel):
    trainer_id: UUID
    is_active: bool


class AdminUserDetail(AdminUserSummary):
    phone: str | None
    timezone: Timezone
    email_verified: bool
    must_change_password: bool
    deleted_at: datetime | None
    trainer_profile: TrainerProfileBrief | None
    coach_profile: CoachProfileBrief | None


class AdminUpdateUser(StrictRequest):
    first_name: str | None = Field(default=None, min_length=1, max_length=100)
    last_name: str | None = Field(default=None, min_length=1, max_length=100)
    phone: str | None = Field(default=None, max_length=32)
    timezone: Timezone | None = None
    email_verified: bool | None = None

    @field_validator(*_NOT_NULLABLE, mode="before")
    @classmethod
    def _required_fields_cannot_be_null(cls, value: object, info: ValidationInfo) -> object:
        if value is None:
            raise ValueError(f"{info.field_name} cannot be null")
        return value

    @field_validator("timezone")
    @classmethod
    def _known_timezone(cls, value: str) -> str:
        return known_timezone(value)


def to_summary(user: User, profile: Profile) -> AdminUserSummary:
    return AdminUserSummary(
        id=user.id,
        email=user.email,
        role=user.role,
        status=user.status,
        first_name=profile.first_name,
        last_name=profile.last_name,
        created_at=user.created_at,
        last_login_at=user.last_login_at,
    )


def to_detail(view: AdminUserView) -> AdminUserDetail:
    user, profile = view.user, view.profile
    return AdminUserDetail(
        **to_summary(user, profile).model_dump(),
        phone=profile.phone,
        timezone=profile.timezone,
        email_verified=user.is_email_verified,
        must_change_password=user.must_change_password,
        deleted_at=user.deleted_at,
        trainer_profile=(
            TrainerProfileBrief(business_name=view.trainer.business_name, slug=view.trainer.slug)
            if view.trainer
            else None
        ),
        coach_profile=(
            CoachProfileBrief(trainer_id=view.coach.trainer_id, is_active=view.coach.is_active)
            if view.coach
            else None
        ),
    )
```

`src/api/v1/admin/routes.py` (append; imports `Query`, `PageDep`, `CursorPage`, `UserFilter`, `AdminService`, `get_admin_service`, `Role`, `UserStatus`):

```python
_AdminServiceDep = Annotated[AdminService, Depends(get_admin_service)]
_COMMON_ERRORS = (ErrorCode.UNAUTHENTICATED, ErrorCode.FORBIDDEN, ErrorCode.IMPERSONATION_FORBIDDEN)


@router.get(
    "/users",
    response_model=CursorPage[AdminUserSummary],
    summary="List users",
    operation_id="admin_list_users",
    responses=error_responses(*_COMMON_ERRORS, ErrorCode.VALIDATION_ERROR),
)
async def list_users(
    _: _AdminDep,
    service: _AdminServiceDep,
    page: PageDep,
    role: Role | None = None,
    status: UserStatus | None = None,
    trainer_id: UUID | None = None,
    query: Annotated[str | None, Query(min_length=2, max_length=100)] = None,
) -> CursorPage[AdminUserSummary]:
    rows, next_cursor = await service.list_users(
        UserFilter(role=role, status=status, trainer_id=trainer_id, query=query), page
    )
    return CursorPage(items=[to_summary(user, profile) for user, profile in rows], next_cursor=next_cursor)


@router.get(
    "/users/{user_id}",
    response_model=AdminUserDetail,
    summary="Get a user",
    operation_id="admin_get_user",
    responses=error_responses(*_COMMON_ERRORS, ErrorCode.NOT_FOUND),
)
async def get_user(user_id: UUID, _: _AdminDep, service: _AdminServiceDep) -> AdminUserDetail:
    return to_detail(await service.get_user(user_id))


@router.patch(
    "/users/{user_id}",
    response_model=AdminUserDetail,
    summary="Edit a user",
    operation_id="admin_update_user",
    responses=error_responses(
        *_COMMON_ERRORS, ErrorCode.NOT_FOUND, ErrorCode.USER_ERASED, ErrorCode.VALIDATION_ERROR
    ),
)
async def update_user(
    user_id: UUID,
    body: AdminUpdateUser,
    admin: _AdminDep,
    ctx: RequestContextDep,
    service: _AdminServiceDep,
) -> AdminUserDetail:
    view = await service.update_user(
        admin_id=admin.user_id,
        user_id=user_id,
        changes=body.model_dump(exclude_unset=True),
        ctx=ctx,
    )
    return to_detail(view)
```

**Step 4: Run tests to verify they pass**

Run: `uv run pytest tests -q && uv run ruff check . && uv run mypy src tests`
Expected: PASS. If `test__admin_users__filters_by_trainer_tenant` raises a SQLAlchemy "cartesian product"/correlation error, add `.correlate(User)` is already present; check that `.exists()` is applied to a `select(...)` and not to a `Select` with `.scalar_subquery()`.

**Step 5: Commit**

```bash
git add src tests
git commit -m "feat(admin): add user directory, detail and PATCH endpoints (TASK-003, FR-021, FR-022)"
```

---

### Task 10: Provision trainer and resend invite (US-01.01)

**Files:**
- Modify: `src/services/admin.py`, `src/api/v1/admin/schemas.py`, `src/api/v1/admin/routes.py`
- Test: `tests/e2e/test_admin_provisioning.py`

**Step 1: Write the failing tests**

```python
from http import HTTPStatus

from httpx import AsyncClient
from pytest import mark
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.config import Settings
from src.core.errors import ErrorCode
from src.core.ports import JobName
from src.core.security import PasswordHasher
from src.models.audit import AuditLog
from src.models.enums import UserStatus
from src.models.identity import OneTimeToken, User
from tests.conftest import STRONG_PASSWORD
from tests.e2e.conftest import bearer, login
from tests.fakes.queue import InMemoryJobQueue
from tests.helpers import create_admin, create_trainer, create_user, read, reveal_token

pytestmark = mark.integration

_PROVISION = "/api/v1/admin/users/trainers"
_BODY = {
    "email": "new.trainer@example.com",
    "first_name": "Nina",
    "last_name": "Coach",
    "business_name": "Nina Tennis",
    "slug": "nina-tennis",
    "timezone": "Europe/Minsk",
}


async def _admin(client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher) -> dict[str, str]:
    await create_admin(db_session, hasher)
    return bearer((await login(client, "admin@example.com"))["access_token"])


async def test__provision_trainer__creates_pending_trainer_token_job_and_audit(
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    job_queue: InMemoryJobQueue,
) -> None:
    headers = await _admin(client, db_session, hasher)

    response = await client.post(_PROVISION, json=_BODY, headers=headers)

    async def state(session: AsyncSession) -> tuple[User, int, list[str]]:
        user = (await session.execute(select(User).where(User.email == _BODY["email"]))).scalar_one()
        tokens = len((await session.execute(select(OneTimeToken))).scalars().all())
        actions = list((await session.execute(select(AuditLog.action))).scalars())
        return user, tokens, actions

    user, tokens, actions = await read(db_session, state)
    body = response.json()
    assert response.status_code == HTTPStatus.CREATED
    assert body == {
        "id": str(user.id),
        "email": _BODY["email"],
        "business_name": "Nina Tennis",
        "slug": "nina-tennis",
        "status": "pending",
    }
    assert (user.status, user.must_change_password, tokens) == (UserStatus.PENDING, True, 1)
    assert "trainer.created" in actions
    assert [(job.job, job.job_id.startswith("send_trainer_invite:")) for job in job_queue.sent] == [
        (JobName.SEND_TRAINER_INVITE, True)
    ]


async def test__provision_trainer__invite_token_completes_setup_and_unlocks_login(
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    job_queue: InMemoryJobQueue,
    settings: Settings,
) -> None:
    headers = await _admin(client, db_session, hasher)
    await client.post(_PROVISION, json=_BODY, headers=headers)
    token = await reveal_token(db_session, settings, job_queue, JobName.SEND_TRAINER_INVITE)

    setup = await client.post(
        "/api/v1/auth/setup", json={"token": token, "new_password": STRONG_PASSWORD}
    )

    assert setup.status_code == HTTPStatus.OK
    assert setup.json()["user"]["status"] == "active"


async def test__provision_trainer__duplicate_email_and_slug_are_409_from_constraints(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    headers = await _admin(client, db_session, hasher)
    await create_trainer(db_session, hasher, email="taken@example.com", slug="taken")

    email = await client.post(_PROVISION, json={**_BODY, "email": "taken@example.com"}, headers=headers)
    slug = await client.post(_PROVISION, json={**_BODY, "slug": "taken"}, headers=headers)

    assert (email.json()["error_code"], slug.json()["error_code"]) == (
        ErrorCode.EMAIL_TAKEN,
        ErrorCode.SLUG_TAKEN,
    )


async def test__provision_trainer__validation_and_authorization(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    headers = await _admin(client, db_session, hasher)
    trainer = await create_trainer(db_session, hasher)
    trainer_headers = bearer((await login(client, "trainer@example.com"))["access_token"])
    assert trainer.id

    bad_slug = await client.post(_PROVISION, json={**_BODY, "slug": "Bad Slug"}, headers=headers)
    bad_zone = await client.post(_PROVISION, json={**_BODY, "timezone": "Mars/Base"}, headers=headers)
    forbidden = await client.post(_PROVISION, json=_BODY, headers=trainer_headers)

    assert (bad_slug.status_code, bad_zone.status_code, forbidden.status_code) == (
        HTTPStatus.UNPROCESSABLE_ENTITY,
        HTTPStatus.UNPROCESSABLE_ENTITY,
        HTTPStatus.FORBIDDEN,
    )


async def test__resend_invite__supersedes_token_and_queues_a_new_job(
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    job_queue: InMemoryJobQueue,
) -> None:
    headers = await _admin(client, db_session, hasher)
    created = (await client.post(_PROVISION, json=_BODY, headers=headers)).json()

    response = await client.post(f"/api/v1/admin/users/{created['id']}/resend-invite", headers=headers)

    async def open_tokens(session: AsyncSession) -> int:
        rows = await session.execute(select(OneTimeToken).where(OneTimeToken.used_at.is_(None)))
        return len(rows.scalars().all())

    assert (response.status_code, response.json()) == (HTTPStatus.ACCEPTED, {"status": "accepted"})
    assert await read(db_session, open_tokens) == 1
    assert len(job_queue.sent) == 2


async def test__resend_invite__rejects_non_pending_or_non_trainer_and_rate_limits(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    headers = await _admin(client, db_session, hasher)
    active = await create_trainer(db_session, hasher)
    player = await create_user(db_session, hasher, email="p@example.com", status=UserStatus.PENDING)
    pending = (await client.post(_PROVISION, json=_BODY, headers=headers)).json()

    active_response = await client.post(f"/api/v1/admin/users/{active.id}/resend-invite", headers=headers)
    player_response = await client.post(f"/api/v1/admin/users/{player.id}/resend-invite", headers=headers)
    codes = [
        (await client.post(f"/api/v1/admin/users/{pending['id']}/resend-invite", headers=headers)).status_code
        for _ in range(4)
    ]

    assert active_response.json()["error_code"] == ErrorCode.INVALID_STATE_TRANSITION
    assert player_response.json()["error_code"] == ErrorCode.INVALID_STATE_TRANSITION
    assert codes == [HTTPStatus.ACCEPTED] * 3 + [HTTPStatus.TOO_MANY_REQUESTS]
```

(Remove the stray `assert trainer.id` / unused `trainer` variable when writing; it only marks the fixture use.)

**Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/e2e/test_admin_provisioning.py -q`
Expected: FAIL (405/404 on `/admin/users/trainers`).

**Step 3: Write minimal implementation**

`src/api/v1/admin/schemas.py` (append; imports `Literal`, `EmailStr`, `StringConstraints`... use `Field(pattern=...)`):

```python
class ProvisionTrainer(StrictRequest):
    email: EmailStr
    first_name: str = Field(min_length=1, max_length=100)
    last_name: str = Field(min_length=1, max_length=100)
    business_name: str = Field(min_length=1, max_length=150)
    slug: str = Field(min_length=3, max_length=60, pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
    timezone: Timezone

    @field_validator("timezone")
    @classmethod
    def _known_timezone(cls, value: str) -> str:
        return known_timezone(value)


class ProvisionTrainerResponse(BaseModel):
    id: UUID
    email: str
    business_name: str
    slug: str
    status: Literal["pending"] = "pending"
```

`src/services/admin.py` (add imports `timedelta`, `uuid7`, `token_urlsafe`, `JobName`, `RESEND_INVITE_PER_TARGET`, `OneTimeTokenPurpose`, `Role`, `Profile`, `TrainerProfile`):

```python
@dataclass(frozen=True)
class NewTrainer:
    email: str
    first_name: str
    last_name: str
    business_name: str
    slug: str
    timezone: str


    async def provision_trainer(
        self, *, admin_id: UUID, data: NewTrainer, ctx: RequestContext
    ) -> tuple[User, TrainerProfile]:
        # Unusable random password (FR-020); hashed outside any transaction (argon2 is slow).
        password_hash = await self._hasher.hash(token_urlsafe(32))
        async with self._uow.begin():
            user = User(
                id=uuid7(),
                email=data.email,
                password_hash=password_hash,
                role=Role.TRAINER,
                status=UserStatus.PENDING,
                must_change_password=True,
            )
            trainer = TrainerProfile(
                user_id=user.id, business_name=data.business_name, slug=data.slug
            )
            self._users.add(
                user,
                Profile(
                    user_id=user.id,
                    first_name=data.first_name,
                    last_name=data.last_name,
                    timezone=data.timezone,
                ),
            )
            self._admin.add_trainer_profile(trainer)
            # Duplicates surface here as IntegrityError and UnitOfWork translates the constraint
            # name to EMAIL_TAKEN / SLUG_TAKEN. No pre-check: it would race anyway.
            await self._admin.flush()
            await self._issue_invite(user.id)
            self._audit.record(
                "trainer.created",
                actor_user_id=admin_id,
                target_type="user",
                target_id=user.id,
                metadata={"slug": data.slug},
                ctx=ctx,
            )
        return user, trainer

    async def resend_invite(
        self, *, admin_id: UUID, user_id: UUID, ctx: RequestContext
    ) -> None:
        await self._limiter.hit(RESEND_INVITE_PER_TARGET, str(user_id))
        async with self._uow.begin():
            user = await self._users.get_for_update(user_id)
            if user is None:
                raise _not_found()
            if user.role is not Role.TRAINER or user.status is not UserStatus.PENDING:
                raise DomainError(
                    ErrorCode.INVALID_STATE_TRANSITION, "Only a pending trainer can be re-invited."
                )
            await self._issue_invite(user.id)
            self._audit.record(
                "trainer.invite_resent",
                actor_user_id=admin_id,
                target_type="user",
                target_id=user.id,
                ctx=ctx,
            )

    async def _issue_invite(self, user_id: UUID) -> None:
        await self._issuer.issue(
            user_id,
            OneTimeTokenPurpose.TRAINER_SETUP,
            timedelta(hours=self._settings.trainer_setup_ttl_hours),
            JobName.SEND_TRAINER_INVITE,
        )
```

Place `_issue_invite` after the public methods and `_view` at the bottom of the class per the project's "private helpers at the bottom" rule.

Routes (append; imports `HTTPStatus`, `AcceptedResponse` from `src.api.v1.auth.schemas`, `NewTrainer`):

```python
@router.post(
    "/users/trainers",
    status_code=HTTPStatus.CREATED,
    response_model=ProvisionTrainerResponse,
    summary="Provision a trainer",
    operation_id="admin_provision_trainer",
    responses=error_responses(
        *_COMMON_ERRORS, ErrorCode.EMAIL_TAKEN, ErrorCode.SLUG_TAKEN, ErrorCode.VALIDATION_ERROR
    ),
)
async def provision_trainer(
    body: ProvisionTrainer, admin: _AdminDep, ctx: RequestContextDep, service: _AdminServiceDep
) -> ProvisionTrainerResponse:
    user, trainer = await service.provision_trainer(
        admin_id=admin.user_id,
        data=NewTrainer(**body.model_dump()),
        ctx=ctx,
    )
    return ProvisionTrainerResponse(
        id=user.id, email=user.email, business_name=trainer.business_name, slug=trainer.slug
    )


@router.post(
    "/users/{user_id}/resend-invite",
    status_code=HTTPStatus.ACCEPTED,
    response_model=AcceptedResponse,
    summary="Re-send the trainer invite",
    operation_id="admin_resend_invite",
    responses=error_responses(
        *_COMMON_ERRORS,
        ErrorCode.NOT_FOUND,
        ErrorCode.INVALID_STATE_TRANSITION,
        ErrorCode.RATE_LIMITED,
    ),
)
async def resend_invite(
    user_id: UUID, admin: _AdminDep, ctx: RequestContextDep, service: _AdminServiceDep
) -> AcceptedResponse:
    await service.resend_invite(admin_id=admin.user_id, user_id=user_id, ctx=ctx)
    return AcceptedResponse()
```

Route order matters: `/users/trainers` must be declared before `/users/{user_id}` routes that take a UUID path param only for GET/PATCH; POST `/users/trainers` has no clash because `{user_id}` routes with POST are `/users/{user_id}/...` (different segment count). Keep as written.

**Step 4: Run tests to verify they pass**

Run: `uv run pytest tests -q`
Expected: PASS. If the flush fails with an FK-ordering error (`profiles` before `users`), add `await self._admin.flush()` right after `self._users.add(...)` and again after the trainer profile.

**Step 5: Commit**

```bash
git add src tests
git commit -m "feat(admin): provision trainers and re-send invites (TASK-003, US-01.01)"
```

---

### Task 11: Deactivate and reactivate (US-01.12; revised for D-05, D-08, D-10)

**Files:**
- Modify: `src/core/logging.py` (add `"reason"` to `_SENSITIVE_KEYS`), `src/repositories/tenancy.py` (`tenant_user_ids`), `src/repositories/admin.py` (`add_status_change`), `src/services/principal_cache.py` (`invalidate_many`), `src/services/admin.py`, `src/api/v1/admin/schemas.py`, `src/api/v1/admin/routes.py`
- Test: `tests/unit/test_logging.py` (or the existing redaction test module), `tests/unit/test_principal_cache.py`, `tests/integration/test_tenant_user_ids.py`, `tests/integration/test_admin_service_status.py`, `tests/e2e/test_admin_status.py`

Rules this task implements (do not re-derive): check order `404 -> 403 FORBIDDEN -> 409 USER_ERASED -> 409 INVALID_STATE_TRANSITION`; reason text only in `user_status_changes.reason`; audit metadata is `{"status_change_id", "reason_provided"}`; cache invalidation after commit, by user id, in chunks of 500, `RedisError` swallowed and logged.

**Step 1: Write the failing tests**

`tests/unit/test_logging.py` (append; reuse the module's existing `redact_pii` import):

```python
def test__redact_pii__reason_key_is_redacted() -> None:
    assert redact_pii(None, "info", {"reason": "parent complained", "event": "x"}) == {
        "reason": "[REDACTED]",
        "event": "x",
    }
```

`tests/unit/test_principal_cache.py` (use that module's existing cache fixture; if it builds `PrincipalCache(redis, ttl_seconds=30)` inline, do the same):

```python
async def test__principal_cache__invalidate_many_drops_every_user_and_bumps_generation(
    redis: FakeAsyncRedis,
) -> None:
    cache = PrincipalCache(redis, ttl_seconds=30)
    first, second = uuid4(), uuid4()
    state = PrincipalState(Role.PLAYER, UserStatus.ACTIVE, False, True, True)
    generations_before = {}
    for user_id in (first, second):
        generations_before[user_id] = await cache.generation(user_id)
        await cache.set(user_id, None, state, generation=generations_before[user_id])

    await cache.invalidate_many([first, second, first])  # duplicate id is processed once

    assert [await cache.get(first, None), await cache.get(second, None)] == [None, None]
    assert [await cache.generation(user_id) for user_id in (first, second)] == [
        generations_before[first] + 1,
        generations_before[second] + 1,
    ]


async def test__principal_cache__invalidate_many_uses_one_pipeline_per_chunk(
    mocker: MockerFixture,
) -> None:
    redis = mocker.MagicMock()
    pipelines: list[object] = []

    def make_pipeline(*, transaction: bool) -> object:
        pipeline = mocker.MagicMock()
        pipeline.__aenter__ = mocker.AsyncMock(return_value=pipeline)
        pipeline.__aexit__ = mocker.AsyncMock(return_value=False)
        pipeline.execute = mocker.AsyncMock()
        pipelines.append(pipeline)
        return pipeline

    redis.pipeline.side_effect = make_pipeline
    cache = PrincipalCache(redis, ttl_seconds=30)

    await cache.invalidate_many([uuid4() for _ in range(1001)])

    assert len(pipelines) == 3  # 500 + 500 + 1
```

(imports: `from pytest_mock import MockerFixture`.)

`tests/integration/test_tenant_user_ids.py` (use the `db_session`, `hasher`, `clock` fixtures and the `tests/helpers.py` factories):

```python
async def test__tenant_user_ids__returns_only_users_whose_cached_context_depends_on_the_trainer(
    db_session: AsyncSession, hasher: PasswordHasher, clock: FrozenClock
) -> None:
    trainer = await create_trainer(db_session, hasher)
    active_parent = await create_user(db_session, hasher, email="active@example.com")
    ended_parent = await create_user(db_session, hasher, email="ended@example.com")
    child_login = await create_user(db_session, hasher, email="child@example.com")
    active_coach, _ = await create_coach(db_session, hasher, trainer)
    inactive_coach, inactive_coach_profile = await create_coach(
        db_session, hasher, trainer, email="coach2@example.com"
    )
    kid = await create_player_profile(db_session, active_parent, is_dependent=True, login_user=child_login)
    ended = await create_player_profile(db_session, ended_parent)
    await link_player(db_session, trainer, kid, linked_at=clock.now())
    ended_link = await link_player(db_session, trainer, ended, linked_at=clock.now())
    async with db_session.begin():
        ended_link.status = LinkStatus.INACTIVE
        db_session.add(ended_link)
        inactive_coach_profile.is_active = False
        db_session.add(inactive_coach_profile)

    async def ids(session: AsyncSession) -> set[UUID]:
        return set(await TenancyRepository(session).tenant_user_ids(trainer.id))

    assert await read(db_session, ids) == {active_parent.id, child_login.id, active_coach.id}
```

Adapt the factory signatures to `tests/helpers.py` (`create_coach(..., email=...)`; if `link_player` returns the link row use it, else select it). The trainer itself is not returned by `tenant_user_ids`: the service adds it.

`tests/integration/test_admin_service_status.py`:

```python
async def test__set_active__redis_error_after_commit_is_logged_and_the_change_stays_committed(
    db_session: AsyncSession,
    hasher: PasswordHasher,
    builder: ServiceBuilder,
    mocker: MockerFixture,
) -> None:
    admin = await create_admin(db_session, hasher)
    user = await create_user(db_session, hasher, email="p@example.com")
    service = builder.admin()
    mocker.patch.object(
        PrincipalCache, "invalidate_many", side_effect=RedisError("down")
    )

    view = await service.deactivate(admin_id=admin.id, user_id=user.id, reason=None, ctx=make_ctx())

    assert view.status is UserStatus.INACTIVE
    assert await read(db_session, _status_of(user.id)) is UserStatus.INACTIVE
```

(`_status_of(user_id)` is a small helper returning an async callable `(session) -> UserStatus` doing `select(User.status)`. Imports: `from redis.exceptions import RedisError`, `from pytest_mock import MockerFixture`, `from src.services.principal_cache import PrincipalCache`.)

`tests/e2e/test_admin_status.py`:

```python
from http import HTTPStatus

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


async def _admin(client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher) -> dict[str, str]:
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

    async def state(session: AsyncSession) -> tuple[list[bool], list[dict[str, str] | None], list[UserStatusChange]]:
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
    assert (await client.get("/api/v1/me", headers=bearer(user_tokens["access_token"]))).status_code == HTTPStatus.UNAUTHORIZED
    relogin = await client.post(
        "/api/v1/auth/login", json={"identifier": "p@example.com", "password": "correct-horse-battery-staple-91"}
    )
    assert relogin.status_code == HTTPStatus.UNAUTHORIZED


async def test__deactivate_without_reason__audit_flag_is_false_and_reason_is_null(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    headers = await _admin(client, db_session, hasher)
    user = await create_user(db_session, hasher, email="p@example.com")

    await client.post(f"{_USERS}/{user.id}/deactivate", headers=headers)

    async def state(session: AsyncSession) -> tuple[str | None, dict[str, str] | None]:
        reason = (await session.execute(select(UserStatusChange.reason))).scalar_one()
        audit = (await session.execute(select(AuditLog.metadata_).where(AuditLog.action == "user.deactivated"))).scalar_one()
        return reason, audit

    reason, audit = await read(db_session, state)
    assert reason is None
    assert audit is not None and audit["reason_provided"] == "false"


async def test__deactivate_then_reactivate__round_trip_and_invalid_transitions(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    headers = await _admin(client, db_session, hasher)
    user = await create_user(db_session, hasher, email="p@example.com")

    reactivate_active = await client.post(f"{_USERS}/{user.id}/reactivate", headers=headers)
    first = await client.post(f"{_USERS}/{user.id}/deactivate", headers=headers)
    second = await client.post(f"{_USERS}/{user.id}/deactivate", headers=headers)
    back = await client.post(f"{_USERS}/{user.id}/reactivate", json={"reason": "appeal accepted"}, headers=headers)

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
    pending = await create_user(db_session, hasher, email="a@example.com", status=UserStatus.PENDING)
    gone = await create_user(db_session, hasher, email="b@example.com", status=UserStatus.DELETED)

    results = {
        "unknown": await client.post(f"{_USERS}/{uuid4()}/deactivate", headers=headers),
        "pending_deactivate": await client.post(f"{_USERS}/{pending.id}/deactivate", headers=headers),
        "pending_reactivate": await client.post(f"{_USERS}/{pending.id}/reactivate", headers=headers),
        "deleted_deactivate": await client.post(f"{_USERS}/{gone.id}/deactivate", headers=headers),
        "deleted_reactivate": await client.post(f"{_USERS}/{gone.id}/reactivate", headers=headers),
        "self_deactivate": await client.post(f"{_USERS}/{admin_id}/deactivate", headers=headers),
        "self_reactivate": await client.post(f"{_USERS}/{admin_id}/reactivate", headers=headers),
        "admin_deactivate": await client.post(f"{_USERS}/{other_admin.id}/deactivate", headers=headers),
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


async def test__deactivate__non_admin_is_forbidden_and_impersonated_token_is_impersonation_forbidden(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    headers = await _admin(client, db_session, hasher)
    target = await create_user(db_session, hasher, email="t@example.com")
    await create_user(db_session, hasher, email="other@example.com")
    other_tokens = await login(client, "other@example.com")
    started = (
        await client.post(f"{_USERS}/{target.id}/impersonate", json={"reason": "support ticket"}, headers=headers)
    ).json()

    plain = await client.post(f"{_USERS}/{target.id}/deactivate", headers=bearer(other_tokens["access_token"]))
    impersonated = await client.post(f"{_USERS}/{target.id}/deactivate", headers=bearer(started["access_token"]))

    assert (plain.status_code, plain.json()["error_code"]) == (HTTPStatus.FORBIDDEN, ErrorCode.FORBIDDEN)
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
    await client.post(f"{_USERS}/{user.id}/impersonate", json={"reason": "support ticket"}, headers=headers)

    await client.post(f"{_USERS}/{user.id}/deactivate", headers=headers)

    async def end_reasons(session: AsyncSession) -> list[str | None]:
        rows = await session.execute(select(ImpersonationSession.end_reason))
        return list(rows.scalars())

    assert await read(db_session, end_reasons) == ["deactivated"]
```

Add `from uuid import uuid4`. Drop unused imports when writing.

**Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/unit/test_logging.py tests/unit/test_principal_cache.py tests/integration/test_tenant_user_ids.py tests/integration/test_admin_service_status.py tests/e2e/test_admin_status.py -q`
Expected: FAIL (`AttributeError: invalidate_many`, `tenant_user_ids`, `UserStatusChange` rows missing, 404/405 on the routes). Integration and e2e need Docker.

**Step 3: Write minimal implementation**

`src/core/logging.py`: add `"reason",` to `_SENSITIVE_KEYS` (admin free text must never reach logs, D-10).

`src/services/principal_cache.py` (`from collections.abc import Awaitable, Sequence`; `from itertools import batched`):

```python
_INVALIDATE_CHUNK_SIZE = 500

    async def invalidate_many(self, user_ids: Sequence[UUID]) -> None:
        """One MULTI pipeline per chunk. Per user the order INCR generation, EXPIRE, DEL is kept (generation guard)."""
        for chunk in batched(dict.fromkeys(user_ids), _INVALIDATE_CHUNK_SIZE):
            async with self._redis.pipeline(transaction=True) as pipeline:
                for user_id in chunk:
                    pipeline.incr(_generation_key(user_id))
                    pipeline.expire(_generation_key(user_id), _GENERATION_TTL_SECONDS)
                    pipeline.delete(_key(user_id))
                await pipeline.execute()
```

`src/repositories/tenancy.py` (add `union` to the sqlalchemy import; `LinkStatus` from `src.models.enums`):

```python
    async def tenant_user_ids(self, trainer_id: UUID) -> list[UUID]:
        """Users whose cached tenant context can change with the trainer status (D-08).

        Only active links of active profiles and active coaches: ended links and inactive coaches already
        cache `context_valid = false` and do not depend on the trainer status.
        """
        active_links = (
            TrainerPlayerLink.trainer_id == trainer_id,
            TrainerPlayerLink.status == LinkStatus.ACTIVE,
            PlayerProfile.is_active.is_(True),
        )
        owners = (
            select(PlayerProfile.owner_user_id)
            .join(TrainerPlayerLink, TrainerPlayerLink.player_profile_id == PlayerProfile.id)
            .where(*active_links)
        )
        child_logins = (
            select(PlayerProfile.login_user_id)
            .join(TrainerPlayerLink, TrainerPlayerLink.player_profile_id == PlayerProfile.id)
            .where(*active_links, PlayerProfile.login_user_id.is_not(None))
        )
        coaches = select(CoachProfile.user_id).where(
            CoachProfile.trainer_id == trainer_id, CoachProfile.is_active.is_(True)
        )
        result = await self._session.execute(union(owners, child_logins, coaches))
        return list(result.scalars())
```

`src/repositories/admin.py`:

```python
    def add_status_change(self, row: UserStatusChange) -> None:
        self._session.add(row)
```

`src/services/admin.py` (imports: `from redis.exceptions import RedisError`, `from structlog import get_logger`, `from uuid import uuid7`, `UserStatusChange`; module constant `_logger = get_logger(__name__)`):

```python
    async def deactivate(
        self, *, admin_id: UUID, user_id: UUID, reason: str | None, ctx: RequestContext
    ) -> AdminUserView:
        return await self._set_active(admin_id, user_id, reason, ctx, activate=False)

    async def reactivate(
        self, *, admin_id: UUID, user_id: UUID, reason: str | None, ctx: RequestContext
    ) -> AdminUserView:
        return await self._set_active(admin_id, user_id, reason, ctx, activate=True)

    async def _set_active(
        self, admin_id: UUID, user_id: UUID, reason: str | None, ctx: RequestContext, *, activate: bool
    ) -> AdminUserView:
        """Plan D-05 (revised): 404, 403, USER_ERASED, INVALID_STATE_TRANSITION, in that order."""
        async with self._uow.begin():
            user = await self._users.get_for_update(user_id)
            if user is None:
                raise _not_found()
            if user.role is Role.SUPER_ADMIN or user.id == admin_id:
                raise DomainError(ErrorCode.FORBIDDEN, "Operation not permitted.")
            if user.status is UserStatus.DELETED:
                raise DomainError(ErrorCode.USER_ERASED, "User was erased.")
            expected = UserStatus.INACTIVE if activate else UserStatus.ACTIVE
            if user.status is not expected:
                raise DomainError(
                    ErrorCode.INVALID_STATE_TRANSITION, f"User is {user.status.value}."
                )
            now = self._clock.now()
            previous_status = user.status
            user.status = UserStatus.ACTIVE if activate else UserStatus.INACTIVE
            change = UserStatusChange(
                id=uuid7(),
                user_id=user.id,
                actor_user_id=admin_id,
                from_status=previous_status,
                to_status=user.status,
                reason=reason,  # free text lives here, never in audit_log (D-10)
                occurred_at=now,
            )
            self._admin.add_status_change(change)
            if not activate:
                await self._refresh_tokens.revoke_user_families(user.id, now)
                await self._impersonations.close_for_targets([user.id], now, "deactivated")
            self._audit.record(
                "user.reactivated" if activate else "user.deactivated",
                actor_user_id=admin_id,
                target_type="user",
                target_id=user.id,
                metadata={
                    "status_change_id": str(change.id),
                    "reason_provided": "true" if reason else "false",
                },
                ctx=ctx,
            )
            affected = [user.id]
            is_trainer = user.role is Role.TRAINER
            if is_trainer:
                # After get_for_update on the trainer; R-02 FOR SHARE blocks new links until commit.
                affected += await self._tenancy.tenant_user_ids(user.id)
            view = await self._view(user)
        # After commit, so a concurrent reader cannot re-cache the old state (generation guard).
        try:
            await self._cache.invalidate_many(affected)
        except RedisError:
            # Committed change must not become a 500 (a retry would get a misleading 409). TTL bounds staleness.
            _logger.warning(
                "principal_cache.invalidate_failed",
                user_count=len(affected),
                trainer_id=str(user_id) if is_trainer else None,
            )
        return view
```

Do not log the exception text or `exc_info`: a Redis error message can carry the connection URL.

`src/api/v1/admin/schemas.py`:

```python
class StatusChangeRequest(StrictRequest):
    reason: str | None = Field(default=None, max_length=500)
```

Routes (add `ErrorCode.FORBIDDEN` and `ErrorCode.IMPERSONATION_FORBIDDEN` to the documented errors if `_COMMON_ERRORS` does not already contain them):

```python
@router.post(
    "/users/{user_id}/deactivate",
    response_model=AdminUserDetail,
    summary="Deactivate a user",
    operation_id="admin_deactivate_user",
    responses=error_responses(
        *_COMMON_ERRORS,
        ErrorCode.FORBIDDEN,
        ErrorCode.IMPERSONATION_FORBIDDEN,
        ErrorCode.NOT_FOUND,
        ErrorCode.USER_ERASED,
        ErrorCode.INVALID_STATE_TRANSITION,
    ),
)
async def deactivate_user(
    user_id: UUID,
    admin: _AdminDep,
    ctx: RequestContextDep,
    service: _AdminServiceDep,
    body: StatusChangeRequest | None = None,
) -> AdminUserDetail:
    view = await service.deactivate(
        admin_id=admin.user_id, user_id=user_id, reason=body.reason if body else None, ctx=ctx
    )
    return to_detail(view)
```

and the same for `/reactivate` with `service.reactivate`, `operation_id="admin_reactivate_user"`.

**Step 4: Run tests to verify they pass**

Run: `uv run pytest tests -q && uv run ruff check . && uv run mypy src tests`
Expected: PASS

**Step 5: Commit**

```bash
git add src tests
git commit -m "feat(admin): deactivate and reactivate users, reasons outside audit_log, batched cache invalidation (TASK-003, US-01.12)"
```

---

### Task 12: GDPR erasure with the empty-tenant rule (US-01.13, R-02)

**Files:**
- Modify: `src/core/security.py` (`erasure_email_hash`), `src/services/erasure.py` (full implementation), `src/services/factory.py` (real `ErasureService`), `src/repositories/users.py` (`lock_active_trainer_for_share`), `src/services/players.py` (use the lock), `src/api/v1/admin/schemas.py`, `src/api/v1/admin/routes.py`, `tests/helpers.py` (`text_columns_containing`)
- Create: `src/repositories/erasure.py` (includes `scrub_reasons`, D-10)
- Test: `tests/unit/test_admin_helpers.py`, `tests/e2e/test_admin_erasure.py`, `tests/integration/test_erasure_race.py`

**Step 1: Write the failing tests**

`tests/unit/test_admin_helpers.py` (append):

```python
from datetime import date

from src.services.erasure import add_years


def test__add_years__handles_leap_day() -> None:
    assert add_years(date(2028, 2, 29), 7) == date(2035, 2, 28)
    assert add_years(date(2026, 12, 15), 7) == date(2033, 12, 15)


def test__erasure_email_hash__is_stable_case_insensitive_input_and_key_separated() -> None:
    salt = "s" * 16

    first = erasure_email_hash("Parent@Example.com", salt)

    assert first == erasure_email_hash("parent@example.com", salt)
    assert first != hmac_hash("parent@example.com", salt)  # not the IP/UA key (D-06)
    assert len(first) == 64
```

(imports: `from src.core.security import erasure_email_hash, hmac_hash`.)

`src/core/security.py` (public function next to `hmac_hash`; uses the existing `_derive_key`; add module constant `_ERASURE_EMAIL_INFO = b"erasure-email"` beside `_GRACE_INFO`):

```python
def erasure_email_hash(email: str, salt: str) -> str:
    """HMAC of an erased email under a purpose-bound key, so the IP/UA key cannot confirm emails (D-06)."""
    key = _derive_key(salt.encode(), _ERASURE_EMAIL_INFO)
    return hmac_new(key, email.lower().encode(), sha256).hexdigest()
```

`tests/helpers.py` (append; imports `text`):

```python
async def text_columns_containing(session: AsyncSession, needle: str) -> list[str]:
    """`table.column` names whose text, citext or jsonb value contains `needle` (case-insensitive)."""

    async def scan(inner: AsyncSession) -> list[str]:
        columns = (
            await inner.execute(
                text(
                    "SELECT table_name, column_name FROM information_schema.columns "
                    "WHERE table_schema = 'public' AND table_name <> 'alembic_version' "
                    "AND (data_type IN ('text', 'character varying', 'jsonb') "
                    "OR udt_name = 'citext')"
                )
            )
        ).all()
        found: list[str] = []
        for table, column in columns:
            hit = await inner.execute(
                text(f'SELECT 1 FROM "{table}" WHERE "{column}"::text ILIKE :needle LIMIT 1'),  # noqa: S608
                {"needle": f"%{needle}%"},
            )
            if hit.first() is not None:
                found.append(f"{table}.{column}")
        return found

    return await read(session, scan)
```

(Identifiers come from `information_schema`, never from input.)

`tests/e2e/test_admin_erasure.py`:

```python
from http import HTTPStatus
from uuid import uuid4

from httpx import AsyncClient
from pytest import mark
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.config import Settings
from src.core.errors import ErrorCode
from src.core.security import PasswordHasher, erasure_email_hash
from src.models.audit import AuditLog
from src.models.enums import LinkStatus, ShareLinkKind, UserStatus
from src.models.identity import (
    ImpersonationSession,
    Profile,
    RefreshToken,
    User,
    UserErasure,
    UserStatusChange,
)
from src.models.profiles import CoachProfile, PlayerProfile, ShareLink, TrainerPlayerLink, TrainerProfile
from tests.e2e.conftest import bearer, login
from tests.fakes.clock import FrozenClock
from tests.helpers import (
    create_admin,
    create_coach,
    create_player_profile,
    create_share_link,
    create_trainer,
    create_user,
    link_player,
    read,
    text_columns_containing,
)

pytestmark = mark.integration

_USERS = "/api/v1/admin/users"
_PARENT_EMAIL = "parent.secret@example.com"
_CHILD_LOGIN = "kid.login@example.com"


async def _admin(client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher) -> dict[str, str]:
    await create_admin(db_session, hasher)
    return bearer((await login(client, "admin@example.com"))["access_token"])


async def test__erase_parent__anonymises_cascades_to_dependents_and_leaves_no_plaintext_email(
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    settings: Settings,
    clock: FrozenClock,
) -> None:
    headers = await _admin(client, db_session, hasher)
    trainer = await create_trainer(db_session, hasher)
    parent = await create_user(db_session, hasher, email=_PARENT_EMAIL)
    child_login = await create_user(db_session, hasher, email=_CHILD_LOGIN)
    kid = await create_player_profile(
        db_session, parent, is_dependent=True, login_user=child_login, display_name="Kid Secret"
    )
    await link_player(db_session, trainer, kid, linked_at=clock.now())
    await create_share_link(
        db_session, trainer, kind=ShareLinkKind.COACH_UNIQUE, target_email=_PARENT_EMAIL
    )
    await login(client, _PARENT_EMAIL)
    # D-10: free text that names the person lives in mutable tables and must be scrubbed on erasure.
    await client.post(
        f"{_USERS}/{parent.id}/deactivate", json={"reason": f"complaint from {_PARENT_EMAIL}"}, headers=headers
    )
    await client.post(f"{_USERS}/{parent.id}/reactivate", json={"reason": "resolved"}, headers=headers)
    await client.post(
        f"{_USERS}/{parent.id}/impersonate", json={"reason": f"support for {_PARENT_EMAIL}"}, headers=headers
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
        names = (await session.get(Profile, parent.id))
        scrubbed_reasons = {
            "status": list((await session.execute(select(UserStatusChange.reason))).scalars()),
            "impersonation": list(
                (await session.execute(select(ImpersonationSession.reason))).scalars()
            ),
        }
        erased_audit_metadata = (
            await session.execute(select(AuditLog.metadata_).where(AuditLog.action == "user.erased"))
        ).scalar_one()
        return {
            "erased_audit_metadata": erased_audit_metadata,
            "scrubbed_reasons": scrubbed_reasons,
            "users": users, "ledger": ledger, "profile": profile, "link": link,
            "families": families, "audit": audit, "share_email": share_email, "names": names,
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
    assert all(row.erased_by == (await _admin_id(db_session)) for row in ledger)
    assert (data["profile"].display_name, data["profile"].is_active) == ("Deleted Player", False)  # type: ignore[attr-defined]
    assert data["link"].status is LinkStatus.INACTIVE  # type: ignore[attr-defined]
    assert data["families"] == [True]
    assert "user.erased" in data["audit"]  # type: ignore[operator]
    erased_audit = data["erased_audit_metadata"]
    assert set(erased_audit) >= {"erasure_id", "reason_provided"}  # type: ignore[arg-type]
    assert "gdpr request 77" not in str(erased_audit)  # D-10
    assert data["share_email"] == f"erased+{parent.id}@invalid"
    assert (data["names"].first_name, data["names"].last_name) == ("Deleted", "User")  # type: ignore[attr-defined]

    for needle in (_PARENT_EMAIL, _CHILD_LOGIN, "Kid Secret"):
        assert await text_columns_containing(db_session, needle) == []  # FR-024 scan, reasons included


async def test__erase__second_call_is_already_erased_and_login_is_impossible(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    headers = await _admin(client, db_session, hasher)
    user = await create_user(db_session, hasher, email=_PARENT_EMAIL)

    first = await client.delete(f"{_USERS}/{user.id}?reason=gdpr", headers=headers)
    second = await client.delete(f"{_USERS}/{user.id}", headers=headers)
    relogin = await client.post(
        "/api/v1/auth/login", json={"identifier": _PARENT_EMAIL, "password": "correct-horse-battery-staple-91"}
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

    unknown = await client.delete(f"{_USERS}/{uuid4()}", headers=headers)
    self_erase = await client.delete(f"{_USERS}/{own_id}", headers=headers)
    admin_erase = await client.delete(f"{_USERS}/{other.id}", headers=headers)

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
    kid = await create_player_profile(db_session, parent, is_dependent=True, display_name="Kid Name")
    await link_player(db_session, trainer, kid, linked_at=clock.now())
    await create_share_link(db_session, trainer)

    response = await client.delete(f"{_USERS}/{trainer.id}", headers=headers)

    assert (response.status_code, response.json()["error_code"]) == (
        HTTPStatus.CONFLICT,
        ErrorCode.TENANT_NOT_EMPTY,
    )
    assert response.json()["details"] == {
        "active_player_links": "1",
        "active_coaches": "1",
        "active_share_links": "1",
    }
    assert "Kid Name" not in response.text and str(kid.id) not in response.text


async def test__erase_trainer__succeeds_after_the_tenant_is_emptied_and_frees_the_slug(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, clock: FrozenClock
) -> None:
    headers = await _admin(client, db_session, hasher)
    trainer = await create_trainer(db_session, hasher)
    _, coach_profile = await create_coach(db_session, hasher, trainer)
    parent = await create_user(db_session, hasher, email="parent@example.com")
    kid = await create_player_profile(db_session, parent, is_dependent=True)
    await link_player(db_session, trainer, kid, linked_at=clock.now())
    share = await create_share_link(db_session, trainer)
    async with db_session.begin():
        await db_session.execute(update(TrainerPlayerLink).values(status=LinkStatus.INACTIVE))
        await db_session.execute(update(CoachProfile).values(is_active=False))
        await db_session.execute(update(ShareLink).where(ShareLink.id == share.id).values(is_active=False))
    assert coach_profile.id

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
        await client.post(f"{_USERS}/{user.id}/impersonate", json={"reason": "support ticket"}, headers=headers)
    ).json()

    response = await client.delete(f"{_USERS}/{user.id}", headers=bearer(started["access_token"]))

    assert response.json()["error_code"] == ErrorCode.IMPERSONATION_FORBIDDEN
```

Add a small `_admin_id(session)` helper at the bottom of the module (`select(User.id).where(User.email == "admin@example.com")` inside `read`). `legal_retention_until` `"2033-12-14"` follows from the `START` clock date `2026-12-14` plus 7 years. Drop unused imports when writing. If `client.request("DELETE", ..., json=...)` is rejected by httpx, use `client.request(method="DELETE", url=..., json=...)`.

`tests/integration/test_erasure_race.py`:

```python
from asyncio import create_task, sleep
from uuid import uuid7

from pytest import mark, raises
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from src.core.errors import DomainError, ErrorCode
from src.core.security import PasswordHasher
from src.models.enums import LinkSource, LinkStatus, UserStatus
from src.models.profiles import TrainerPlayerLink
from src.repositories.users import UserRepository
from src.services.factory import ServiceBuilder, ServiceDeps
from tests.fakes.clock import FrozenClock
from tests.fakes.queue import InMemoryJobQueue
from tests.helpers import create_admin, create_player_profile, create_trainer, create_user, make_ctx

pytestmark = mark.integration

_BLOCKED_SECONDS = 0.3


async def test__erase_trainer__waits_for_an_in_flight_link_then_reports_tenant_not_empty(
    migrated_engine: AsyncEngine,
    clean_committed_data: None,
    hasher: PasswordHasher,
    clock: FrozenClock,
    service_deps: ServiceDeps,
    job_queue: InMemoryJobQueue,
) -> None:
    async with AsyncSession(migrated_engine, expire_on_commit=False) as setup:
        admin = await create_admin(setup, hasher)
        trainer = await create_trainer(setup, hasher)
        parent = await create_user(setup, hasher, email="parent@example.com")
        kid = await create_player_profile(setup, parent, is_dependent=True)
    async with AsyncSession(migrated_engine, expire_on_commit=False) as redeem, AsyncSession(
        migrated_engine, expire_on_commit=False
    ) as eraser:
        eraser_service = ServiceBuilder(
            session=eraser, queue=job_queue, deps=service_deps
        ).admin()
        async with redeem.begin():
            # What every occupancy-creating path does first (R-02 race control, step 2).
            assert await UserRepository(redeem).lock_active_trainer_for_share(trainer.id)
            redeem.add(
                TrainerPlayerLink(
                    id=uuid7(),
                    trainer_id=trainer.id,
                    player_profile_id=kid.id,
                    source=LinkSource.PARENT,
                    linked_at=clock.now(),
                    status=LinkStatus.ACTIVE,
                )
            )
            await redeem.flush()
            erase = create_task(
                eraser_service.erase(
                    admin_id=admin.id, user_id=trainer.id, reason=None, ctx=make_ctx()
                )
            )
            await sleep(_BLOCKED_SECONDS)
            assert not erase.done()  # blocked on the trainer row lock, not racing past it
        with raises(DomainError) as raised:
            await erase

    assert raised.value.code is ErrorCode.TENANT_NOT_EMPTY
    assert raised.value.details == {
        "active_player_links": "1",
        "active_coaches": "0",
        "active_share_links": "0",
    }


async def test__lock_active_trainer_for_share__is_false_once_the_trainer_is_erased(
    migrated_engine: AsyncEngine,
    clean_committed_data: None,
    hasher: PasswordHasher,
    service_deps: ServiceDeps,
    job_queue: InMemoryJobQueue,
) -> None:
    async with AsyncSession(migrated_engine, expire_on_commit=False) as setup:
        admin = await create_admin(setup, hasher)
        trainer = await create_trainer(setup, hasher)
    async with AsyncSession(migrated_engine, expire_on_commit=False) as session:
        await ServiceBuilder(session=session, queue=job_queue, deps=service_deps).admin().erase(
            admin_id=admin.id, user_id=trainer.id, reason=None, ctx=make_ctx()
        )
    async with AsyncSession(migrated_engine, expire_on_commit=False) as redeem, redeem.begin():
        locked = await UserRepository(redeem).lock_active_trainer_for_share(trainer.id)

    assert locked is False
    assert UserStatus.DELETED  # the redemption path maps `False` to 404 SHARE_LINK_INVALID
```

(Drop the last `assert UserStatus.DELETED` line and its import; it only documents intent. The engine-bound sessions commit for real; `clean_committed_data` truncates afterwards. `eraser_service.erase` on a trainer holding no coaches/links is blocked only by the lock.)

**Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/unit/test_admin_helpers.py tests/e2e/test_admin_erasure.py tests/integration/test_erasure_race.py -q`
Expected: FAIL (`ImportError: add_years`; `NotImplementedError`; missing `lock_active_trainer_for_share`; 405 on DELETE).

**Step 3: Write minimal implementation**

`src/repositories/users.py`:

```python
    async def lock_active_trainer_for_share(self, trainer_id: UUID) -> bool:
        """`SELECT ... FOR SHARE` on an active trainer row (TASK-002 R-02, race control step 2).

        Every path that creates tenant occupancy calls this first. The FK insert alone takes only
        FOR KEY SHARE, which an anonymising UPDATE does not conflict with. False means the trainer
        is gone or not active: the caller reports the target as not found.
        """
        result = await self._session.execute(
            select(User.id)
            .where(
                User.id == trainer_id,
                User.role == Role.TRAINER,
                User.status == UserStatus.ACTIVE,
            )
            .with_for_update(read=True)
        )
        return result.scalar_one_or_none() is not None
```

(import `Role`, `UserStatus` from `src.models.enums`.)

`src/services/players.py` in `PlayerService.create`, replace the loop that adds links with:

```python
            now = self._clock.now()
            for trainer_id in dict.fromkeys(data.trainer_ids):
                if not await self._users.lock_active_trainer_for_share(trainer_id):
                    raise _not_found()
                self._players.add_link(_new_link(trainer_id, profile.id, now))
```

and add a `users: UserRepository` constructor argument (`self._users = users`); in `ServiceBuilder.players()` pass `users=UserRepository(self._session)`. Update the one direct construction of `PlayerService` in tests (`grep -rn "PlayerService(" tests`) the same way.

`src/repositories/erasure.py`:

```python
from datetime import datetime
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.enums import LinkStatus
from src.models.identity import ImpersonationSession, OneTimeToken, UserErasure, UserStatusChange
from src.models.profiles import CoachProfile, PlayerProfile, ShareLink, TrainerPlayerLink, TrainerProfile


class ErasureRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    def add_ledger_row(self, row: UserErasure) -> None:
        self._session.add(row)

    async def owned_profiles(self, owner_id: UUID) -> list[PlayerProfile]:
        result = await self._session.execute(
            select(PlayerProfile)
            .where(PlayerProfile.owner_user_id == owner_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        return list(result.scalars())

    async def deactivate_links(self, profile_ids: list[UUID]) -> None:
        await self._session.execute(
            update(TrainerPlayerLink)
            .where(TrainerPlayerLink.player_profile_id.in_(profile_ids))
            .values(status=LinkStatus.INACTIVE)
            .execution_options(synchronize_session=False)
        )

    async def trainer_profile(self, user_id: UUID) -> TrainerProfile | None:
        return await self._session.get(TrainerProfile, user_id)

    async def coach_profiles(self, user_id: UUID) -> list[CoachProfile]:
        result = await self._session.execute(
            select(CoachProfile).where(CoachProfile.user_id == user_id)
        )
        return list(result.scalars())

    async def replace_share_link_email(self, original: str, placeholder: str) -> None:
        """Any tenant's link addressed to the erased person (CITEXT, so case-insensitive)."""
        await self._session.execute(
            update(ShareLink)
            .where(ShareLink.target_email == original)
            .values(target_email=placeholder)
            .execution_options(synchronize_session=False)
        )

    async def scrub_reasons(self, user_ids: list[UUID]) -> None:
        """D-10: admin free text about the erased users is removed from mutable tables.

        `audit_log` never holds free text, so these two tables are the only places to scrub.
        `user_erasures.reason` is the justification of the erasure record and is kept until the D-06 purge.
        """
        await self._session.execute(
            update(UserStatusChange)
            .where(UserStatusChange.user_id.in_(user_ids))
            .values(reason=None)
            .execution_options(synchronize_session=False)
        )
        await self._session.execute(
            update(ImpersonationSession)
            .where(ImpersonationSession.target_user_id.in_(user_ids))
            .values(reason=None)
            .execution_options(synchronize_session=False)
        )

    async def purge_tokens(self, user_ids: list[UUID], now: datetime) -> None:
        await self._session.execute(
            update(OneTimeToken)
            .where(OneTimeToken.user_id.in_(user_ids))
            .values(
                payload=None,
                delivery_ciphertext=None,
                used_at=func.coalesce(OneTimeToken.used_at, now),
            )
            .execution_options(synchronize_session=False)
        )
```

`src/services/erasure.py` (replace the stub):

```python
from dataclasses import dataclass
from datetime import date, datetime
from secrets import token_urlsafe
from uuid import UUID, uuid7

from src.core.config import Settings
from src.core.context import RequestContext
from src.core.errors import DomainError, ErrorCode
from src.core.ports import Clock
from src.core.security import PasswordHasher, erasure_email_hash
from src.db.session import UnitOfWork
from src.models.enums import Role, UserStatus
from src.models.identity import User, UserErasure
from src.repositories.erasure import ErasureRepository
from src.repositories.impersonation import ImpersonationRepository
from src.repositories.refresh_tokens import RefreshTokenRepository
from src.repositories.tenancy import TenancyRepository
from src.repositories.users import UserRepository
from src.services.audit import AuditService
from src.services.principal_cache import PrincipalCache

_ERASED_FIRST_NAME = "Deleted"
_ERASED_LAST_NAME = "User"
_ERASED_PLAYER_NAME = "Deleted Player"
_ERASED_TRAINER_NAME = "Deleted Trainer"


@dataclass(frozen=True)
class ErasureResult:
    user_id: UUID
    erased_at: datetime
    legal_retention_until: date
    erased_dependent_count: int


class ErasureService:
    """GDPR erasure by in-place anonymisation (BR-011). Never deletes a users row."""

    def __init__(
        self,
        *,
        uow: UnitOfWork,
        users: UserRepository,
        erasure: ErasureRepository,
        refresh_tokens: RefreshTokenRepository,
        impersonations: ImpersonationRepository,
        tenancy: TenancyRepository,
        audit: AuditService,
        hasher: PasswordHasher,
        principal_cache: PrincipalCache,
        clock: Clock,
        settings: Settings,
    ) -> None:
        self._uow = uow
        self._users = users
        self._erasure = erasure
        self._refresh_tokens = refresh_tokens
        self._impersonations = impersonations
        self._tenancy = tenancy
        self._audit = audit
        self._hasher = hasher
        self._cache = principal_cache
        self._clock = clock
        self._settings = settings

    async def erase(
        self, *, admin_id: UUID, target_id: UUID, reason: str | None, ctx: RequestContext
    ) -> ErasureResult:
        """Check order (R-02): 404, 403 (admin or self), ALREADY_ERASED, then TENANT_NOT_EMPTY."""
        # One unusable random password for everything erased here; hashed outside the transaction.
        unusable_hash = await self._hasher.hash(token_urlsafe(32))
        async with self._uow.begin():
            now = self._clock.now()
            target = await self._users.get_for_update(target_id)  # lock BEFORE counting (R-02)
            if target is None:
                raise DomainError(ErrorCode.NOT_FOUND, "User not found.")
            if target.role is Role.SUPER_ADMIN or target.id == admin_id:
                raise DomainError(ErrorCode.FORBIDDEN, "Operation not permitted.")
            if target.status is UserStatus.DELETED:
                raise DomainError(ErrorCode.ALREADY_ERASED, "User was already erased.")
            if target.role is Role.TRAINER:
                occupancy = await self._tenancy.trainer_occupancy(target.id, now=now)
                if not occupancy.is_empty:
                    raise DomainError(
                        ErrorCode.TENANT_NOT_EMPTY,
                        "Trainer still has active players, coaches or share links.",
                        details=occupancy.as_error_details(),
                    )
            profiles = await self._erasure.owned_profiles(target.id)
            users = [target, *await self._child_logins(profiles)]
            ledger_ids: dict[UUID, UUID] = {}
            for user in users:
                ledger_ids[user.id] = await self._anonymise_user(
                    user, admin_id, reason, unusable_hash, now
                )
            await self._anonymise_roles(target, profiles)
            user_ids = [user.id for user in users]
            await self._impersonations.close_for_targets(user_ids, now, "erased")
            await self._erasure.purge_tokens(user_ids, now)
            await self._erasure.scrub_reasons(user_ids)  # D-10
            dependents = sum(1 for profile in profiles if profile.is_dependent)
            self._audit.record(
                "user.erased",
                actor_user_id=admin_id,
                target_type="user",
                target_id=target.id,
                metadata={
                    "role": target.role.value,
                    "erased_dependent_count": str(dependents),
                    "erasure_id": str(ledger_ids[target.id]),  # reason text stays in user_erasures (D-10)
                    "reason_provided": "true" if reason else "false",
                },
                ctx=ctx,
            )
        await self._cache.invalidate_many(user_ids)
        return ErasureResult(
            user_id=target.id,
            erased_at=now,
            legal_retention_until=add_years(now.date(), self._settings.erasure_retention_years),
            erased_dependent_count=dependents,
        )

    async def _child_logins(self, profiles: list[PlayerProfile]) -> list[User]:
        children: list[User] = []
        for profile in profiles:
            if profile.login_user_id is None:
                continue
            child = await self._users.get_for_update(profile.login_user_id)
            if child is not None and child.status is not UserStatus.DELETED:
                children.append(child)
        return children

    async def _anonymise_user(
        self, user: User, admin_id: UUID, reason: str | None, unusable_hash: str, now: datetime
    ) -> UUID:
        """Returns the id of the retention-ledger row written for this user."""
        original_email = user.email
        placeholder = f"erased+{user.id}@invalid"
        ledger_id = uuid7()
        self._erasure.add_ledger_row(
            UserErasure(
                id=ledger_id,
                original_user_id=user.id,
                original_email_hash=erasure_email_hash(
                    original_email, self._settings.hash_salt.get_secret_value()
                ),
                erased_by=admin_id,
                reason=reason,
                erased_at=now,
                legal_retention_until=add_years(now.date(), self._settings.erasure_retention_years),
            )
        )
        await self._erasure.replace_share_link_email(original_email, placeholder)
        user.email = placeholder
        user.username = None
        user.password_hash = unusable_hash
        user.status = UserStatus.DELETED
        user.deleted_at = now
        user.is_email_verified = False
        user.must_change_password = False
        profile = await self._users.get_profile(user.id)
        if profile is not None:
            profile.first_name = _ERASED_FIRST_NAME
            profile.last_name = _ERASED_LAST_NAME
            profile.phone = None
            profile.school = None
            profile.avatar_key = None  # the stored object is purged by a follow-up job (D-07)
        await self._refresh_tokens.revoke_user_families(user.id, now)
        return ledger_id

    async def _anonymise_roles(self, target: User, profiles: list[PlayerProfile]) -> None:
        for player in profiles:
            player.display_name = _ERASED_PLAYER_NAME
            player.birth_date = None
            player.gender = None
            player.skill_level = None
            player.school = None
            player.jersey_number = None
            player.emergency_contact = None
            player.is_active = False
        if profiles:
            await self._erasure.deactivate_links([player.id for player in profiles])
        if target.role is Role.TRAINER:
            trainer = await self._erasure.trainer_profile(target.id)
            if trainer is not None:
                trainer.business_name = _ERASED_TRAINER_NAME
                trainer.slug = f"deleted-{target.id.hex}"  # frees the public slug
                trainer.logo_key = None
        if target.role is Role.COACH:
            for coach in await self._erasure.coach_profiles(target.id):
                coach.bio = None
                coach.credentials = None
                coach.certifications = []
                coach.is_public = False
                coach.is_active = False


def add_years(day: date, years: int) -> date:
    try:
        return day.replace(year=day.year + years)
    except ValueError:  # 29 February into a non-leap year
        return day.replace(year=day.year + years, day=28)
```

Add `from src.models.profiles import PlayerProfile` to the imports. Check `CoachProfile.bio/credentials` are nullable (`Text` columns shown as `Mapped[str | None]` in the model: yes).

`src/services/factory.py`: add

```python
    def _erasure(self) -> ErasureService:
        deps = self._deps
        return ErasureService(
            uow=self._uow(),
            users=UserRepository(self._session),
            erasure=ErasureRepository(self._session),
            refresh_tokens=RefreshTokenRepository(self._session),
            impersonations=ImpersonationRepository(self._session),
            tenancy=TenancyRepository(self._session),
            audit=self._audit(),
            hasher=deps.hasher,
            principal_cache=self._cache(),
            clock=deps.clock,
            settings=deps.settings,
        )
```

and use `erasure=self._erasure()` in `admin()` (replace the stub `ErasureService()`).

`src/api/v1/admin/schemas.py`:

```python
class EraseRequest(StrictRequest):
    reason: str | None = Field(default=None, max_length=500)


class ErasureResponse(BaseModel):
    user_id: UUID
    erased_at: datetime
    legal_retention_until: date
    erased_dependent_count: int
```

(`from datetime import date, datetime`.)

Route:

```python
@router.delete(
    "/users/{user_id}",
    response_model=ErasureResponse,
    summary="Erase a user (GDPR)",
    operation_id="admin_erase_user",
    responses=error_responses(
        *_COMMON_ERRORS,
        ErrorCode.NOT_FOUND,
        ErrorCode.ALREADY_ERASED,
        ErrorCode.TENANT_NOT_EMPTY,
    ),
)
async def erase_user(
    user_id: UUID,
    admin: _AdminDep,
    ctx: RequestContextDep,
    service: _AdminServiceDep,
    body: EraseRequest | None = None,
    reason: Annotated[str | None, Query(max_length=500)] = None,
) -> ErasureResponse:
    result = await service.erase(
        admin_id=admin.user_id,
        user_id=user_id,
        reason=(body.reason if body and body.reason else reason),
        ctx=ctx,
    )
    return ErasureResponse(
        user_id=result.user_id,
        erased_at=result.erased_at,
        legal_retention_until=result.legal_retention_until,
        erased_dependent_count=result.erased_dependent_count,
    )
```

**Step 4: Run tests to verify they pass**

Run: `uv run pytest tests -q && uv run ruff check . && uv run mypy src tests`
Expected: PASS. If the FR-024 scan finds the email in `audit_log`, an earlier audit row leaked it: fix the writer, never the scan. The `refresh_tokens.ip_hash/ua_hash` are HMACs, not plaintext.

**Step 5: Commit**

```bash
git add src tests
git commit -m "feat(admin): GDPR erasure with empty-tenant rule and FOR SHARE hook (TASK-003, US-01.13, R-02)"
```

---

### Task 13: Impersonation expiry sweeper cron and erasure-ledger purge (D-06)

**Files:**
- Modify: `src/jobs/identity_jobs.py`, `src/jobs/worker.py`, `src/repositories/erasure.py` (`delete_past_retention`)
- Test: `tests/integration/test_identity_jobs.py`

This task has two parts, each with its own red/green/commit cycle: Part A is the impersonation sweeper (steps 1 to 5 below), Part B (after the Part A commit) is the nightly `purge_erasure_ledger`.

**Step 1: Write the failing test**

```python
async def test__expire_impersonation_sessions__closes_due_sessions_revokes_family_and_audits(
    db_session: AsyncSession,
    hasher: PasswordHasher,
    clock: FrozenClock,
    settings: Settings,
    builder: ServiceBuilder,
    session_factory_for_jobs: object,
) -> None:
    admin = await create_admin(db_session, hasher)
    first = await create_user(db_session, hasher, email="a@example.com")
    second = await create_user(db_session, hasher, email="b@example.com")
    await builder.impersonation().start(admin_id=admin.id, target_id=first.id, reason="ticket one", ctx=make_ctx())
    clock.advance(timedelta(minutes=30))
    await builder.impersonation().start(admin_id=admin.id, target_id=second.id, reason="ticket two", ctx=make_ctx())
    clock.advance(timedelta(minutes=31))  # first is past 60 min, second is not

    await expire_impersonation_sessions(_ctx(session_factory_for_jobs, RecordingEmailSender(), settings, clock))

    async def state(session: AsyncSession) -> tuple[dict[UUID, str | None], list[str]]:
        ended = {
            row.target_user_id: row.end_reason
            for row in (await session.execute(select(ImpersonationSession))).scalars()
        }
        revoked_users = [
            row.user_id
            for row in (await session.execute(select(RefreshToken).where(RefreshToken.revoked_at.is_not(None)))).scalars()
        ]
        actions = list((await session.execute(select(AuditLog.action))).scalars())
        return ended, [str(u) for u in revoked_users] + actions

    ended, rest = await read(db_session, state)
    assert ended == {first.id: "expired", second.id: None}
    assert str(first.id) in rest and str(second.id) not in rest
    assert rest.count("impersonation.expired") == 1
```

Add imports (`UUID`, `select`, `ImpersonationSession`, `RefreshToken`, `AuditLog`, `ServiceBuilder`, `create_admin`, `make_ctx`, `read`, `expire_impersonation_sessions`).

**Step 2: Run test to verify it fails**

Run: `uv run pytest tests/integration/test_identity_jobs.py -q`
Expected: FAIL with `ImportError: cannot import name 'expire_impersonation_sessions'`.

**Step 3: Write minimal implementation**

`src/jobs/identity_jobs.py` (imports `AuditRepository`, `AuditService`, `ImpersonationRepository`, `RefreshTokenRepository`):

```python
_SWEEP_BATCH = 500


async def expire_impersonation_sessions(ctx: Mapping[str, Any]) -> None:
    """Cron every 5 min. Cleanup only: `get_principal` already rejects an expired session."""
    clock: Clock = ctx["clock"]
    session_factory: SessionFactory = ctx["session_factory"]
    while True:
        async with session_factory() as session, session.begin():
            now = clock.now()
            closed = await ImpersonationRepository(session).expire_due(now, _SWEEP_BATCH)
            tokens = RefreshTokenRepository(session)
            audit = AuditService(AuditRepository(session), clock)
            for session_id, family_id, admin_id, target_id in closed:
                await tokens.revoke_family(family_id, now)
                audit.record(
                    "impersonation.expired",
                    actor_user_id=None,
                    act_user_id=admin_id,
                    target_type="user",
                    target_id=target_id,
                    metadata={"session_id": str(session_id), "trigger": "sweeper"},
                )
        if len(closed) < _SWEEP_BATCH:
            return
```

`src/jobs/worker.py`:

```python
from arq import cron

from src.jobs.identity_jobs import (
    expire_impersonation_sessions,
    send_password_reset,
    send_trainer_invite,
    send_verification_email,
)

_EVERY_FIVE_MINUTES = set(range(0, 60, 5))

class WorkerSettings:
    functions = [send_password_reset, send_verification_email, send_trainer_invite]
    cron_jobs = [cron(expire_impersonation_sessions, minute=_EVERY_FIVE_MINUTES)]
```

**Step 4: Run test to verify it passes**

Run: `uv run pytest tests/integration/test_identity_jobs.py -q && uv run mypy src`
Expected: PASS. Smoke the worker module import: `uv run python -c "import src.jobs.worker"` (needs the `DATABASE_URL`/`REDIS_URL` etc. env of the local setup; skip if unavailable and say so in the report).

**Step 5: Commit**

```bash
git add src tests
git commit -m "feat(jobs): sweep expired impersonation sessions every 5 minutes (TASK-003)"
```

#### Part B: `purge_erasure_ledger` (D-06)

`legal_retention_until` is only a label unless something deletes the row. The nightly job removes ledger rows whose retention date is strictly in the past. `legal_retention_until == today` is kept; `< today` is deleted.

**Step B1: Write the failing test** (append to `tests/integration/test_identity_jobs.py`)

```python
async def test__purge_erasure_ledger__deletes_only_rows_strictly_past_retention(
    db_session: AsyncSession,
    clock: FrozenClock,
    settings: Settings,
    session_factory_for_jobs: object,
) -> None:
    today = clock.now().date()
    boundary_rows = {
        "past": today - timedelta(days=1),
        "today": today,
        "future": today + timedelta(days=1),
    }
    async with db_session.begin():
        for retention_until in boundary_rows.values():
            db_session.add(
                UserErasure(
                    id=uuid7(),
                    original_user_id=uuid7(),
                    original_email_hash="h" * 64,
                    erased_by=uuid7(),
                    reason=None,
                    erased_at=clock.now(),
                    legal_retention_until=retention_until,
                )
            )

    await purge_erasure_ledger(_ctx(session_factory_for_jobs, RecordingEmailSender(), settings, clock))

    async def remaining(session: AsyncSession) -> set[date]:
        rows = await session.execute(select(UserErasure.legal_retention_until))
        return set(rows.scalars())

    assert await read(db_session, remaining) == {boundary_rows["today"], boundary_rows["future"]}


async def test__purge_erasure_ledger__processes_more_rows_than_one_batch(
    db_session: AsyncSession,
    clock: FrozenClock,
    settings: Settings,
    session_factory_for_jobs: object,
    mocker: MockerFixture,
) -> None:
    mocker.patch("src.jobs.identity_jobs._PURGE_BATCH", 2)
    past = clock.now().date() - timedelta(days=1)
    async with db_session.begin():
        for _ in range(5):
            db_session.add(
                UserErasure(
                    id=uuid7(),
                    original_user_id=uuid7(),
                    original_email_hash="h" * 64,
                    erased_by=uuid7(),
                    reason=None,
                    erased_at=clock.now(),
                    legal_retention_until=past,
                )
            )

    await purge_erasure_ledger(_ctx(session_factory_for_jobs, RecordingEmailSender(), settings, clock))

    async def count(session: AsyncSession) -> int:
        return len(list((await session.execute(select(UserErasure.id))).scalars()))

    assert await read(db_session, count) == 0
```

Imports: `from datetime import date`, `from uuid import uuid7`, `from pytest_mock import MockerFixture`, `UserErasure`, `purge_erasure_ledger`.

**Step B2: Run test to verify it fails**

Run: `uv run pytest tests/integration/test_identity_jobs.py -q -k purge_erasure`
Expected: FAIL with `ImportError: cannot import name 'purge_erasure_ledger'`.

**Step B3: Write minimal implementation**

`src/repositories/erasure.py` (add `delete` to the sqlalchemy import):

```python
    async def delete_past_retention(self, today: date, limit: int) -> int:
        """Deletes at most `limit` ledger rows with `legal_retention_until < today`; returns the count."""
        due_ids = (
            select(UserErasure.id)
            .where(UserErasure.legal_retention_until < today)
            .limit(limit)
        )
        result = await self._session.execute(
            delete(UserErasure)
            .where(UserErasure.id.in_(due_ids))
            .execution_options(synchronize_session=False)
        )
        return result.rowcount
```

(No index: erasure is rare and the table is tiny. `result.rowcount` is typed `int` on `CursorResult`; if mypy reports `Result[Any]`, cast with `cast(CursorResult[Any], result).rowcount`.)

`src/jobs/identity_jobs.py`:

```python
_PURGE_BATCH = 500


async def purge_erasure_ledger(ctx: Mapping[str, Any]) -> None:
    """Nightly cron. Storage limitation (GDPR): the ledger keeps pseudonymous data only until retention ends."""
    clock: Clock = ctx["clock"]
    session_factory: SessionFactory = ctx["session_factory"]
    while True:
        async with session_factory() as session, session.begin():
            deleted = await ErasureRepository(session).delete_past_retention(
                clock.now().date(), _PURGE_BATCH
            )
        if deleted < _PURGE_BATCH:
            return
```

`src/jobs/worker.py`: register next to the sweeper.

```python
_NIGHTLY_HOUR = 3

class WorkerSettings:
    cron_jobs = [
        cron(expire_impersonation_sessions, minute=_EVERY_FIVE_MINUTES),
        cron(purge_erasure_ledger, hour=_NIGHTLY_HOUR, minute=0),
    ]
```

(import `purge_erasure_ledger`; `JobName.PURGE_ERASURE_LEDGER` from Task 2 is the name used in logs and metrics, cron jobs are not enqueued through the `JobQueue`.)

**Step B4: Run test to verify it passes**

Run: `uv run pytest tests/integration/test_identity_jobs.py -q && uv run mypy src`
Expected: PASS

**Step B5: Commit**

```bash
git add src tests
git commit -m "feat(jobs): purge erasure ledger rows past legal_retention_until nightly (TASK-003, D-06)"
```

Runbook note for `docs`/README (one line, Task 15): after a database restore, re-run erasure for every `user_erasures.original_user_id`; retention must be at least as long as the backup retention.

---

### Task 14: R-01 regression tests (admin has no direct parent/trainer actions)

**Files:**
- Create: `tests/e2e/test_r01_super_admin_forbidden.py`

**Step 1: Write the tests**

R-01 is a property of `require_role` (no bypass), so the guard against regressions is one test per role-gated route that exists today, plus the impersonation success path with its audit row. Routes for dependent creation, child login and approvals do not exist yet (see "Deferred acceptance items"); the plan that adds them must append rows to the parametrization.

```python
from http import HTTPStatus
from uuid import uuid4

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

# (method, path) of every route guarded by require_role(...) that super_admin must not reach directly.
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

    response = await client.delete(
        f"/api/v1/trainer/players/{kid.id}", headers=bearer(started["access_token"])
    )

    async def state(session: AsyncSession) -> tuple[list[LinkStatus], list[tuple[str, object, object]]]:
        links = list((await session.execute(select(TrainerPlayerLink.status))).scalars())
        rows = (await session.execute(select(AuditLog))).scalars()
        audit = [(row.action, row.actor_user_id, row.act_user_id) for row in rows]
        return links, audit

    links, audit = await read(db_session, state)
    assert response.status_code == HTTPStatus.NO_CONTENT
    assert links == [LinkStatus.INACTIVE]
    assert ("impersonation.request", trainer.id, admin.id) in audit
    assert ("trainer_link.ended", trainer.id, admin.id) in audit
```

**Step 2: Run the tests**

Run: `uv run pytest tests/e2e/test_r01_super_admin_forbidden.py -q`
Expected: PASS (the behaviour already exists after Tasks 5-8; this task only pins it). To prove the guard is real, temporarily add `or principal.role is Role.SUPER_ADMIN` to the role check in `require_role`, confirm the first test fails, then revert.

**Step 3-4:** none (no production code).

**Step 5: Commit**

```bash
git add tests/e2e/test_r01_super_admin_forbidden.py
git commit -m "test(auth): pin R-01 no super_admin bypass and the audited impersonation path (TASK-003)"
```

---

### Task 15: Specs, NFR-003 check, full verification

**Files:**
- Modify: `specs/api-designer-spec.md`, `specs/architect-architecture.md`, `specs/MANIFEST.md`
- Read first (policy): `specs/MANIFEST.md`, `.claude/DOD.md`

**Step 1: Spec deltas**

`specs/api-designer-spec.md` (do not duplicate text; reference this plan's decision ids):
- Admin module: `email` fields are `str` in responses (D-09). `AdminUserSummary` and `AdminUserDetail` carry `str` email.
- `POST /admin/users/{id}/deactivate|reactivate`: already amended on 2026-12-16 (403 codes, cache wording, reason storage). Task 15 only verifies the text matches the implemented check order and adds the transition table by reference to `specs/architect-architecture.md` [TASK-003] D-05 (do not copy it).
- `DELETE /admin/users/{id}`: `409 TENANT_NOT_EMPTY.details` keys are `active_player_links`, `active_coaches`, `active_share_links`.
- `POST /auth/impersonation/exit`: add that refresh in an impersonation family keeps `act` and is capped at the session end.
- Endpoint index: mark the P3 rows delivered (TASK-003).

`specs/architect-architecture.md`: the section `### [TASK-003] P3 admin phase: revisit of plan decisions D-05, D-06, D-08, D-10 (2026-12-16)` already exists. Extend it (same section, no duplicate) with a `### [TASK-003] P3 admin phase` block with the module placement table (`services/admin.py`, `services/impersonation.py`, `services/erasure.py`, `api/impersonation.py`, `repositories/{admin,impersonation,erasure}.py`), decisions D-01..D-11 in one line each (reference this plan, not a copy), and a resolved/open items list (OI-03.1 object purge; retention period CONFIRM; D-05 and D-10 CONFIRM). Add the ledger-purge runbook line (restore re-erasure; retention >= backup retention). The cache-invalidation wording is already in the spec.

`specs/MANIFEST.md`: the 2026-12-16 "Last Updated" cells and the P3 admin rules bullet already exist. Add only one "Key Decisions" bullet: impersonation session keyed by refresh family, fail-closed audit middleware, erasure ledger with nightly purge. Do not rewrite the existing bullet.

**Step 2: NFR-003 manual check (not CI)**

With a local Postgres at head, seed and explain:

```sql
INSERT INTO users (id, email, password_hash, role, status)
SELECT gen_random_uuid(), 'user' || g || '@example.com', 'x', 'player', 'active'
FROM generate_series(1, 10000) AS g;
INSERT INTO profiles (user_id, first_name, last_name)
SELECT id, 'First' || substr(email, 5, 4), 'Last' FROM users;
ANALYZE users; ANALYZE profiles;
EXPLAIN (ANALYZE, BUFFERS)
SELECT u.*, p.* FROM users u JOIN profiles p ON p.user_id = u.id
WHERE (u.email::text ILIKE '%user42%' OR (p.first_name || ' ' || p.last_name) ILIKE '%user42%')
ORDER BY u.created_at, u.id LIMIT 51;
```

Expected: execution time well under 500 ms; record the plan. A `Seq Scan` on 10 000 rows is acceptable if the time budget holds; if the OR defeats both trigram indexes and time exceeds 100 ms, split the predicate into a `UNION` of two index-backed selects and record the decision in the architecture section.

**Step 3: Full verification (DoD Standard tier, run each, paste evidence in the report)**

```bash
uv run pytest -q
uv run ruff check .
uv run ruff format --check .
uv run mypy src tests
grep -rn "TODO\|FIXME\|HACK" src
git diff --stat
```

Expected: all green; test count = baseline + new tests; no TODO/FIXME in `src`.

**Step 4: Commit**

```bash
git add specs
git commit -m "docs(specs): record P3 admin decisions and deltas (TASK-003)"
```

---

## Self-review against the requirements

| Requirement | Task |
|:---|:---|
| FR-020 provision trainer (201, no password, pending, invite job, 409 via IntegrityError, audit) | 2, 3, 10 |
| FR-021 directory (filters, trigram query, keyset, 200 max) | 1, 9 |
| FR-022 detail and PATCH (names-only audit, 409 USER_ERASED) | 9 |
| FR-023 / US-01.12 deactivate, reactivate (403 codes, D-05 order, D-08 cache, D-10 reasons) | 1, 11 |
| FR-024 / US-01.13 erasure, ledger, no plaintext email scan (reasons scrubbed), ALREADY_ERASED, ledger purge (D-06) | 1, 12, 13 |
| R-02 `TENANT_NOT_EMPTY`, lock order, counts-only details, `FOR SHARE` helper | 12 |
| FR-025 / US-01.07 impersonation start, exit, expiry, per-request audit, header | 1, 4, 5, 6, 7, 8, 13 |
| R-04 `TARGET_NOT_ACTIVE`, check order, per-request status check | 5, 6, 8 |
| R-01 admin 403, impersonation only | 6, 14 |
| `resend-invite` | 10 |

Open items carried out of this plan: D-05 (no cascade to child logins, spec owner), D-06 (retention years, DPO), D-10 (residual risk of third-party names in a reason, DPO); OI-03.1 object purge; R-01 route tests and `FOR SHARE` in redemption for routes not yet built; OI-02.2 unchanged.
