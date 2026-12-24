# Epic-01 P2 Profile Graph, Tenancy and Onboarding Implementation Plan

**Task:** TASK-001

> **For Claude:** Use `git-worktrees` to create isolated workspace, then implement with `coder` skill.

**Goal:** Add the profile graph (trainer / coach / player / dependent profiles, trainer-player links), tenant switching through links, ShareLink onboarding and registration, availability, coach management, child login, email change and avatar upload on top of the P0+P1 auth core.

**Architecture:** Same layering as P1 (`routes -> services -> repositories -> models`, services own transactions via `UnitOfWork`, repositories never commit). `TenantContextService` stops being deny-by-default and reads `trainer_player_links` / `coach_profiles`; `POST /auth/switch-context` rotates the refresh token inside the same family and stores the new `trainer_id`. One new migration (`0002`) adds seven tables, the `timerange` type and a GiST exclusion constraint. Cross-epic and infrastructure dependencies (RSVP, object storage) stay behind Protocols.

**Tech Stack:** Python 3.14, FastAPI, SQLAlchemy 2 async + asyncpg, Alembic, PostgreSQL 16 (`citext`, `btree_gist`), Redis 7 (fakeredis in tests), ARQ behind `JobQueue`, pytest + testcontainers (Docker required for integration and e2e tests), uv, ruff, mypy strict.

---

## Scope

Covers FR-014, FR-030, FR-032..FR-034, FR-036 (child login only), FR-037, FR-040..FR-043, FR-050..FR-052, FR-054, FR-061, FR-062 and the P2 rows of `specs/api-designer-spec.md` (Endpoint Index).

| Area | Endpoints |
|:---|:---|
| Tenancy | `POST /auth/switch-context`, `GET /me/contexts` |
| Onboarding | `POST /auth/register`, `GET/POST /trainer/share-links`, `DELETE /trainer/share-links/{id}`, `GET /public/share-links/{code}` |
| Dependents | `GET/POST /me/players`, `GET/PATCH/DELETE /me/players/{id}`, `POST/DELETE /me/players/{id}/trainers[/{trainer_id}]`, `POST /me/players/{id}/login` |
| Availability | `GET/PUT /me/availability`, `GET/PUT /me/players/{id}/availability`, `GET /trainer/players/{id}/availability`, `GET /trainer/coaches/{id}/availability`, `check_conflict` |
| Coaches | `GET/PATCH /me/coach-profile`, `GET /public/coaches/{id}`, `GET /trainer/coaches`, `POST /trainer/coaches/{id}/deactivate` |
| Account | `POST /me/email-change`, `POST /auth/email-change/confirm`, `POST /me/avatar/upload-url`, `POST /me/avatar/confirm` |

**Out of scope (P3/P4):** admin directory, trainer provisioning, impersonation, GDPR erasure, purchase approvals, branding, camp registration (`camp_submission_id`), `notify_parent_share_link_blocked` job, the `idempotency_keys` table.

Source documents: `tasks/TASK-001/requirements-analyst-requirements.md`, `tasks/TASK-001/brainstorm-design.md`, `specs/architect-architecture.md`, `specs/api-designer-spec.md`. Plan for P0+P1 (done): `tasks/TASK-001/writing-plans-plan.md`.

## Decisions and assumptions to confirm before coding

The documents leave these open or contradict each other. The plan follows the "Chosen" column. Tell the plan author if one is wrong, before Task 2.

| # | Question | Chosen | Why |
|:---|:---|:---|:---|
| P2-D1 | What does `AvailabilityService.check_conflict` mean (FR-042)? | `True` when the requested slot overlaps a window with `is_available=false`, **or** is not fully covered by the union of `is_available=true` windows on that weekday. Half-open `[start, end)`. | The requirement names only boundary minutes (15:59, 16:00, 18:00, 18:01 against 16:00-18:00). Both readings give the same boundary results for a plain available window. Confirm with the Epic-02 owner. |
| P2-D2 | Subject id for coach availability | `subject_type='coach'`, `subject_id = coach user id` (not `coach_profiles.id`) | `coach_profiles` gets a new row when a coach moves trainers; "My Times" must survive that. Players use `player_profiles.id`. |
| P2-D3 | Coach moving between trainers (BR-007 says moving deactivates the old row) vs FR-040 (`409 COACH_ALREADY_ASSIGNED`) | No automatic move. The old trainer deactivates the coach first; only then can another trainer invite them. `POST /trainer/share-links` returns 409 when the target email is a coach with an active row. The partial unique index is the race guard. | Keeps the two documents consistent without an implicit cross-tenant write. |
| P2-D4 | `Idempotency-Key` on `POST /me/players` | Not implemented in P2. The header is ignored. The `idempotency_keys` table arrives in P4 with approvals, where it is mandatory. | The API spec says "accepted", approvals are the real consumer. YAGNI. |
| P2-D5 | Production `ObjectStorage` adapter | Port + in-memory fake + `UnconfiguredObjectStorage` (raises `502 NOT_AVAILABLE`). S3 vs MinIO vs GCS is an infrastructure choice not in any document. | Avatar endpoints are fully tested against the port; plugging a real adapter later touches only `src/integrations/`. **Needs a decision before production use.** |
| P2-D6 | `RsvpGateway` production stub | `NoCommitmentsRsvpGateway` returns "no commitments" (API spec wording), not `NOT_AVAILABLE` (brainstorm wording). | Otherwise every dependent removal fails until Epic-02 exists. |
| P2-D7 | Child login (FR-036) is listed as P4 in the endpoint index | Included in P2 (Task 16), as requested. | The dependents CRUD it depends on is P2 (api spec Open Items). |
| P2-D8 | `CHILD_CANNOT_REDEEM` also enqueues `notify_parent_share_link_blocked` | The `403` is implemented. The job is deferred to P4. | The job needs a new non-token email template and parent lookup. Nothing else in P2 needs it. |
| P2-D9 | `player_profiles.birth_date` and `gender` | Nullable in the DB. Required by the schema and service for dependents. | The parent's own profile is created at registration without a birth date (BR-008 applies to dependents only). |
| P2-D10 | `trainer_profiles` columns | Only `business_name`, `slug`, `logo_key` in `0002`. `address`, `website`, `description`, brand colours arrive in the P3/P4 migrations that use them. | YAGNI, adding nullable columns later is a cheap migration. |
| P2-D11 | Which links make a player "linked" to a trainer (tenant validity) | Active link on the player's **own** profile (`owner_user_id = user AND NOT is_dependent`) or, for a child login user, on the profile where `login_user_id = user`. Links on dependents alone do not give the parent a context. | Matches "each id in `trainer_ids[]` must already be linked to the caller" and "child: link on the child's own profile only". |
| P2-D12 | Role mismatch on redemption | A non-player redeeming `player_static`, or a non-coach redeeming `coach_unique`, gets `409 WRONG_LINK_KIND`. | The spec names only the second case; the first needs a rule. |
| P2-D13 | Signup without a share code | Not supported. `share_code` is required unless `camp_submission_id` (502 until P4). | API spec and FR-030. |
| P2-D14 | `RegisterRequest` makes account fields required, yet `player_profile_ids` only makes sense for a signed-in parent | One model with optional fields: anonymous requires `email, password, first_name, last_name, timezone`; signed in allows only `player_profile_ids`. | The spec shape cannot express the parent case. OpenAPI loses the "required" markers. Accepted 2026-12-23. |
| P2-D15 | What a signed-in parent links | Own profile plus the listed dependents. `linked_player_profile_ids` = created or reactivated now; `already_linked` = nothing changed (then no use counted, no event, no audit). | P2-D11: dependents alone give the parent no context. |
| P2-D16 | Trace of who redeemed | Audit row `share_link.redeemed` (ids only) next to the `registered` event. | `share_link_events` has no `user_id`. |
| P2-D17 | Redemption under impersonation | Allowed, `act_user_id` recorded in the audit row. | Same as other parent actions (TASK-002 R-01). |
| P2-D18 | Rate limit for register | 10/min per IP (`register_rate_limit`, `REGISTER_PER_IP`), for anonymous and signed-in calls, instead of the default 300/min. Decided 2026-12-23. | It hashes passwords and can reveal registered emails. |
| P2-D19 | New account's email verification with a coach link | Stays unverified; a verification mail is sent. | The trainer can copy the code, so holding it does not prove mailbox ownership. |
| P2-D20 | Email change under impersonation | `403 IMPERSONATION_FORBIDDEN` on the request (adds to the spec). | The new address outlives the session and controls password reset. |
| P2-D21 | Email change by a child login | `403 CHILD_FORBIDDEN` (spec says "any"). | A child's own mailbox would allow a password reset outside the parent's control. |
| P2-D22 | Email change limits | 3 requests per hour per user; wrong passwords count against the 5/min login limiter. | Each request mails an arbitrary address. |
| P2-D23 | Side effects of email change | Confirm revokes all refresh families and open reset/verification tokens; a password change or reset cancels a pending email change. | The spec's "all other families" has no current family on a public route. |
| P2-D24 | Avatar rejection codes | Only `422 UPLOAD_REJECTED` (size, type, scan); foreign or unknown key is `404`. | Spec catalogue. No new codes. |
| P2-D25 | Declared avatar type | Kept as the key extension and checked against magic bytes at confirm. | No extra table or column. |

## Pre-checks already done (2026-12-14)

- P0+P1 merged (`e07e6f4`); baseline from `verify-report.md`: 138 tests, ruff, mypy, 98 % coverage green.
- `src/models/identity.py` has `refresh_tokens.trainer_id` already, so switch-context needs no column.
- `PrincipalCache` is already keyed per `(user, trainer)` context; only the validity query changes.
- No `IntegrityError` translation exists yet (design says it must be by constraint name). Task 8 adds it.
- `tests/unit/test_tenancy.py` encodes the P1 deny-by-default rules; Task 5 replaces it.

## Context for the engineer

- Run everything from the worktree root. `uv run pytest -q`, `uv run ruff check .`, `uv run ruff format .`, `uv run mypy src tests`. Integration and e2e tests start Postgres through testcontainers, so Docker must be running.
- Test names: `test__<component>__<behavior>`. Test file order: imports, constants, fixtures, tests, helpers. Mock only external things (Redis is `fakeredis`, jobs are `InMemoryJobQueue`, time is `FrozenClock`).
- DB tests use the `db_session` fixture (savepoint rolled back per test). Touch it only inside `async with session.begin()` or through `tests.helpers.read()`. Concurrency tests (Task 22) use real commits plus the `clean_committed_data` fixture.
- Services own `async with self._uow.begin()`. Collaborator services and repositories never begin a transaction. Hash passwords and run zxcvbn **outside** transactions.
- Raising inside `UnitOfWork.begin()` rolls back. Return a `DomainError` instead of raising when a side effect (family revocation) must commit first, as `AuthService.refresh` does.
- No `datetime.now()`. Use the injected `Clock`.
- No PII in audit `metadata` or logs. IDs, codes and field names only.
- Commit after each task. Never `--no-verify`.

## File map

Create:

| Path | Responsibility |
|:---|:---|
| `src/models/columns.py` | `TimestampMixin` and `enum_column` shared by model modules |
| `src/models/profiles.py` | `TrainerProfile`, `CoachProfile`, `PlayerProfile`, `TrainerPlayerLink`, `ShareLink`, `ShareLinkEvent`, `AvailabilityWindow` |
| `src/db/migrations/versions/0002_profile_graph.py` | Tables, `timerange`, exclusion constraint |
| `src/db/errors.py` | `IntegrityError` -> `DomainError` translation by constraint name |
| `src/core/pagination.py` | Keyset cursor encode/decode, page builder |
| `src/repositories/tenancy.py` | Link-based context queries |
| `src/repositories/players.py`, `coaches.py`, `share_links.py`, `availability.py` | One repository per aggregate |
| `src/services/token_issuer.py` | `OneTimeTokenIssuer` extracted from `AuthService` |
| `src/services/availability.py`, `players.py`, `coaches.py`, `share_links.py`, `registration.py`, `contexts.py`, `email_change.py`, `avatars.py` | Domain services |
| `src/integrations/stub_gateways.py` | `NoCommitmentsRsvpGateway`, `UnconfiguredObjectStorage` |
| `src/api/providers.py` | FastAPI dependency providers for the new services |
| `src/api/v1/{trainer,public}/{__init__,routes,schemas}.py`, `src/api/v1/me/players.py`, `src/api/v1/me/availability.py` | HTTP layer |
| `tests/fakes/storage.py`, `tests/fakes/rsvp.py` | Fakes for the two new ports |

Modify: `src/models/enums.py`, `src/models/identity.py` (imports only), `src/core/ports.py`, `src/core/config.py`, `src/core/rate_limit.py`, `src/db/session.py`, `src/db/migrations/env.py`, `src/services/{tenancy,sessions,auth,profile,factory}.py`, `src/api/{deps,state,lifespan}.py`, `src/api/v1/router.py`, `src/api/v1/auth/{routes,schemas}.py`, `src/api/v1/me/{routes,schemas}.py`, `src/jobs/{identity_jobs,worker}.py`, `tests/conftest.py`, `tests/helpers.py`, `tests/e2e/conftest.py`, `tests/integration/test_migrations.py`.

---

# Phase A: Data layer

### Task 1: Baseline and branch

**Files:** none.

**Step 1: Create the isolated workspace** with `/git-worktrees` (branch `feature/epic-01-p2-profile-graph` from `main`). Skip if the user already did it.

**Step 2: Confirm the baseline is green**

Run: `uv run pytest -q && uv run ruff check . && uv run mypy src tests`
Expected: 138 passed (plus the one existing warning), `All checks passed`, `Success: no issues found`. If Docker is not running the integration tests error out; start Docker first. Do not continue on a red baseline.

No commit.

---

### Task 2: Enums, shared column helpers, profile models

**Files:**
- Create: `src/models/columns.py`, `src/models/profiles.py`
- Modify: `src/models/enums.py`, `src/models/identity.py:1-22`, `src/db/migrations/env.py:8`
- Test: `tests/integration/test_migrations.py` (Task 3 exercises these models)

**Step 1: Extract the shared helpers (refactor, existing tests are the safety net)**

`src/models/columns.py`:

```python
from datetime import datetime
from enum import StrEnum

from sqlalchemy import DateTime, Enum, func
from sqlalchemy.orm import Mapped, mapped_column


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


def enum_column(enum_cls: type[StrEnum], name: str, *, length: int = 32) -> Enum:
    """VARCHAR + named CHECK instead of a native PG enum (cheap to extend in a migration)."""
    return Enum(
        enum_cls,
        name=name,
        native_enum=False,
        length=length,
        values_callable=_values,
        create_constraint=True,
    )


def _values(enum_cls: type[StrEnum]) -> list[str]:
    return [member.value for member in enum_cls]
```

In `src/models/identity.py` delete the local `_values` and `TimestampMixin`, import them (`from src.models.columns import TimestampMixin, enum_column`), and replace the three inline `Enum(...)` blocks with `enum_column(Role, "role")`, `enum_column(UserStatus, "status")`, `enum_column(OneTimeTokenPurpose, "purpose")`. Remove the now unused `Enum`, `func` imports.

Run: `uv run pytest -q tests/integration/test_migrations.py`
Expected: PASS (`test__migration__matches_orm_metadata` proves the schema did not change).

**Step 2: Add enums** to `src/models/enums.py`

```python
class ShareLinkKind(StrEnum):
    PLAYER_STATIC = "player_static"
    COACH_UNIQUE = "coach_unique"


class ShareLinkEventKind(StrEnum):
    OPENED = "opened"
    REGISTERED = "registered"


class LinkStatus(StrEnum):
    ACTIVE = "active"
    INACTIVE = "inactive"


class LinkSource(StrEnum):
    SHARE_LINK = "share_link"
    PARENT = "parent"


class Gender(StrEnum):
    MALE = "male"
    FEMALE = "female"
    OTHER = "other"


class AvailabilitySubject(StrEnum):
    PLAYER = "player"  # subject_id = player_profiles.id
    COACH = "coach"  # subject_id = coach user id (decision P2-D2)
```

**Step 3: Write the models** `src/models/profiles.py`

```python
from datetime import date, datetime, time
from uuid import UUID, uuid7

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    SmallInteger,
    String,
    Text,
    Time,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import CITEXT, JSONB, ExcludeConstraint
from sqlalchemy.orm import Mapped, mapped_column

from src.db.base import Base
from src.models.columns import TimestampMixin, enum_column
from src.models.enums import (
    AvailabilitySubject,
    Gender,
    LinkSource,
    LinkStatus,
    ShareLinkEventKind,
    ShareLinkKind,
)

_USER_FK = ForeignKey("users.id", ondelete="RESTRICT")


class TrainerProfile(TimestampMixin, Base):
    """The tenant root. Created by admin provisioning in P3; tests create it directly."""

    __tablename__ = "trainer_profiles"

    user_id: Mapped[UUID] = mapped_column(_USER_FK, primary_key=True)
    business_name: Mapped[str] = mapped_column(String(200))
    slug: Mapped[str] = mapped_column(String(80), unique=True)
    logo_key: Mapped[str | None] = mapped_column(String(255))


class CoachProfile(TimestampMixin, Base):
    __tablename__ = "coach_profiles"
    __table_args__ = (
        Index(
            "uq_coach_one_active_trainer",
            "user_id",
            unique=True,
            postgresql_where=text("is_active"),
        ),
        Index("ix_coach_profiles_trainer_active", "trainer_id", "is_active"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid7)
    user_id: Mapped[UUID] = mapped_column(_USER_FK)
    trainer_id: Mapped[UUID] = mapped_column(_USER_FK)
    bio: Mapped[str | None] = mapped_column(Text)
    credentials: Mapped[str | None] = mapped_column(Text)
    certifications: Mapped[list[dict[str, str | int | None]]] = mapped_column(
        JSONB, server_default=text("'[]'::jsonb")
    )
    is_public: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    is_active: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    joined_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class PlayerProfile(TimestampMixin, Base):
    __tablename__ = "player_profiles"
    __table_args__ = (
        Index("ix_player_profiles_owner", "owner_user_id"),
        CheckConstraint("jersey_number IS NULL OR jersey_number BETWEEN 0 AND 99", name="jersey"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid7)
    owner_user_id: Mapped[UUID] = mapped_column(_USER_FK)
    login_user_id: Mapped[UUID | None] = mapped_column(_USER_FK, unique=True)
    display_name: Mapped[str] = mapped_column(String(100))
    birth_date: Mapped[date | None] = mapped_column(Date)
    gender: Mapped[Gender | None] = mapped_column(enum_column(Gender, "gender"))
    skill_level: Mapped[str | None] = mapped_column(Text)  # free text until Q-01.01
    school: Mapped[str | None] = mapped_column(String(255))
    jersey_number: Mapped[int | None] = mapped_column(SmallInteger)
    is_dependent: Mapped[bool] = mapped_column(Boolean)
    is_active: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    emergency_contact: Mapped[dict[str, str | None] | None] = mapped_column(JSONB)
    token_spend_requires_approval: Mapped[bool] = mapped_column(
        Boolean, server_default=text("true")
    )


class TrainerPlayerLink(TimestampMixin, Base):
    __tablename__ = "trainer_player_links"
    __table_args__ = (
        UniqueConstraint("trainer_id", "player_profile_id", name="uq_tpl_trainer_player"),
        Index("ix_tpl_trainer_status", "trainer_id", "status"),
        Index("ix_tpl_player_status", "player_profile_id", "status"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid7)
    trainer_id: Mapped[UUID] = mapped_column(_USER_FK)
    player_profile_id: Mapped[UUID] = mapped_column(
        ForeignKey("player_profiles.id", ondelete="RESTRICT")
    )
    source: Mapped[LinkSource] = mapped_column(enum_column(LinkSource, "source"))
    share_link_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("share_links.id", ondelete="RESTRICT")
    )
    linked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    status: Mapped[LinkStatus] = mapped_column(enum_column(LinkStatus, "status"))


class ShareLink(TimestampMixin, Base):
    """BR-013: kind-specific shape is enforced by CHECK constraints, not only by services."""

    __tablename__ = "share_links"
    __table_args__ = (
        CheckConstraint(
            "(kind = 'player_static' AND expires_at IS NULL AND max_uses IS NULL "
            "AND target_email IS NULL) OR "
            "(kind = 'coach_unique' AND expires_at IS NOT NULL AND max_uses = 1 "
            "AND target_email IS NOT NULL)",
            name="kind_shape",
        ),
        CheckConstraint(
            "use_count >= 0 AND (max_uses IS NULL OR use_count <= max_uses)", name="use_count"
        ),
        Index("ix_share_links_trainer", "trainer_id", "created_at"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid7)
    code: Mapped[str] = mapped_column(String(32), unique=True)
    trainer_id: Mapped[UUID] = mapped_column(_USER_FK)
    created_by: Mapped[UUID] = mapped_column(_USER_FK)
    kind: Mapped[ShareLinkKind] = mapped_column(enum_column(ShareLinkKind, "kind"))
    target_email: Mapped[str | None] = mapped_column(CITEXT)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    max_uses: Mapped[int | None] = mapped_column(Integer)
    use_count: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    is_active: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))


class ShareLinkEvent(Base):
    __tablename__ = "share_link_events"
    __table_args__ = (Index("ix_share_link_events_link", "share_link_id", "occurred_at"),)

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid7)
    share_link_id: Mapped[UUID] = mapped_column(ForeignKey("share_links.id", ondelete="RESTRICT"))
    kind: Mapped[ShareLinkEventKind] = mapped_column(enum_column(ShareLinkEventKind, "kind"))
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ua_hash: Mapped[str | None] = mapped_column(String(64))
    ip_hash: Mapped[str | None] = mapped_column(String(64))


class AvailabilityWindow(TimestampMixin, Base):
    """Local wall-clock window; the owner's profile timezone gives it meaning (FR-037)."""

    __tablename__ = "availability_windows"
    __table_args__ = (
        CheckConstraint("weekday BETWEEN 0 AND 6", name="weekday"),
        CheckConstraint("start_time < end_time", name="time_order"),
        # Half-open [start, end): adjacent windows are allowed (G-09).
        ExcludeConstraint(
            ("subject_type", "="),
            ("subject_id", "="),
            ("weekday", "="),
            (text("timerange(start_time, end_time, '[)')"), "&&"),
            using="gist",
            name="ex_availability_no_overlap",
        ),
        Index("ix_availability_subject", "subject_type", "subject_id"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid7)
    subject_type: Mapped[AvailabilitySubject] = mapped_column(
        enum_column(AvailabilitySubject, "subject_type")
    )
    subject_id: Mapped[UUID]
    weekday: Mapped[int] = mapped_column(SmallInteger)
    start_time: Mapped[time] = mapped_column(Time)
    end_time: Mapped[time] = mapped_column(Time)
    is_available: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
```

`src/db/migrations/env.py`: change the import to `from src.models import audit, identity, profiles  # noqa: F401`.

**Step 4: Verify imports and types**

Run: `uv run mypy src && uv run ruff check src`
Expected: no issues. (If `ExcludeConstraint` typing complains, add `# type: ignore[arg-type]  # SQLAlchemy stubs do not accept text() expressions` on that tuple, nothing broader.)

**Step 5: Commit**

```bash
git add src/models src/db/migrations/env.py
git commit -m "feat(models): add profile graph models and shared column helpers (TASK-001 P2)"
```

---

### Task 3: Migration `0002_profile_graph` and constraint tests

**Files:**
- Create: `src/db/migrations/versions/0002_profile_graph.py`
- Modify: `tests/conftest.py` (`_truncate`), `tests/integration/test_migrations.py`

**Step 1: Write the failing tests** (append to `tests/integration/test_migrations.py`; add `from datetime import UTC, datetime`, `from uuid import UUID` and `from sqlalchemy.ext.asyncio import AsyncConnection` to the imports, and extend `_EXPECTED_TABLES` with `"trainer_profiles", "coach_profiles", "player_profiles", "trainer_player_links", "share_links", "share_link_events", "availability_windows"`)

```python
_EXPIRES = datetime(2027, 1, 1, tzinfo=UTC)
_INSERT_LINK = text(
    "INSERT INTO share_links (id, code, trainer_id, created_by, kind, target_email, "
    "expires_at, max_uses) VALUES (gen_random_uuid(), :code, :uid, :uid, :kind, :email, "
    ":expires, :max_uses)"
)
_INSERT_WINDOW = text(
    "INSERT INTO availability_windows (id, subject_type, subject_id, weekday, start_time, "
    "end_time) VALUES (gen_random_uuid(), :subject_type, :subject_id, :weekday, :start, :end)"
)
_INSERT_COACH = text(
    "INSERT INTO coach_profiles (id, user_id, trainer_id, is_active) "
    "VALUES (gen_random_uuid(), :coach, :trainer, :active)"
)


@mark.parametrize(
    ("kind", "email", "expires", "max_uses", "valid"),
    [
        ("player_static", None, None, None, True),
        ("player_static", None, None, 5, False),
        ("player_static", None, _EXPIRES, None, False),
        ("player_static", "x@example.com", None, None, False),
        ("coach_unique", "c@example.com", _EXPIRES, 1, True),
        ("coach_unique", None, _EXPIRES, 1, False),
        ("coach_unique", "c@example.com", None, 1, False),
        ("coach_unique", "c@example.com", _EXPIRES, 2, False),
    ],
)
async def test__share_links__check_constraint_enforces_kind_shape(
    migrated_engine: AsyncEngine,
    kind: str,
    email: str | None,
    expires: datetime | None,
    max_uses: int | None,
    valid: bool,
) -> None:
    params = {"kind": kind, "email": email, "expires": expires, "max_uses": max_uses}
    async with migrated_engine.connect() as connection:
        transaction = await connection.begin()
        params["uid"] = await _insert_user(connection, "t@example.com")
        params["code"] = "c" * 22
        if valid:
            await connection.execute(_INSERT_LINK, params)
        else:
            with raises(IntegrityError):
                await connection.execute(_INSERT_LINK, params)
        await transaction.rollback()


async def test__coach_profiles__one_active_row_per_user(migrated_engine: AsyncEngine) -> None:
    async with migrated_engine.connect() as connection:
        transaction = await connection.begin()
        trainer_a = await _insert_user(connection, "ta@example.com")
        trainer_b = await _insert_user(connection, "tb@example.com")
        coach = await _insert_user(connection, "coach@example.com")
        await connection.execute(_INSERT_COACH, {"coach": coach, "trainer": trainer_a, "active": False})
        await connection.execute(_INSERT_COACH, {"coach": coach, "trainer": trainer_a, "active": True})
        with raises(IntegrityError):
            await connection.execute(
                _INSERT_COACH, {"coach": coach, "trainer": trainer_b, "active": True}
            )
        await transaction.rollback()


@mark.parametrize(
    ("second", "overlaps"),
    [
        ((10, 0, 12, 0), True),  # identical
        ((11, 59, 13, 0), True),  # one minute of overlap
        ((12, 0, 13, 0), False),  # adjacent: half-open range
        ((8, 0, 10, 0), False),  # adjacent from the left
    ],
)
async def test__availability_windows__gist_exclusion_is_half_open(
    migrated_engine: AsyncEngine, second: tuple[int, int, int, int], overlaps: bool
) -> None:
    subject = "00000000-0000-7000-8000-000000000001"
    base = {"subject_type": "player", "subject_id": UUID(subject), "weekday": 1}
    async with migrated_engine.connect() as connection:
        transaction = await connection.begin()
        await connection.execute(_INSERT_WINDOW, {**base, "start": time(10, 0), "end": time(12, 0)})
        row = {**base, "start": time(second[0], second[1]), "end": time(second[2], second[3])}
        if overlaps:
            with raises(IntegrityError, match="ex_availability_no_overlap"):
                await connection.execute(_INSERT_WINDOW, row)
        else:
            await connection.execute(_INSERT_WINDOW, row)
        await transaction.rollback()


async def test__availability_windows__other_weekday_and_other_subject_may_overlap(
    migrated_engine: AsyncEngine,
) -> None:
    base = {"subject_type": "player", "subject_id": uuid4(), "weekday": 1}
    window = {"start": time(10, 0), "end": time(12, 0)}
    async with migrated_engine.connect() as connection:
        transaction = await connection.begin()
        await connection.execute(_INSERT_WINDOW, {**base, **window})
        await connection.execute(_INSERT_WINDOW, {**base, **window, "weekday": 2})
        await connection.execute(_INSERT_WINDOW, {**base, **window, "subject_id": uuid4()})
        await transaction.rollback()


async def test__availability_windows__start_must_precede_end(migrated_engine: AsyncEngine) -> None:
    row = {
        "subject_type": "coach", "subject_id": uuid4(), "weekday": 0,
        "start": time(12, 0), "end": time(12, 0),
    }
    async with migrated_engine.connect() as connection:
        transaction = await connection.begin()
        with raises(IntegrityError):
            await connection.execute(_INSERT_WINDOW, row)
        await transaction.rollback()


async def _insert_user(connection: AsyncConnection, email: str) -> UUID:
    result = await connection.execute(
        text(
            "INSERT INTO users (id, email, password_hash, role, status) "
            "VALUES (gen_random_uuid(), :email, 'x', 'player', 'active') RETURNING id"
        ),
        {"email": email},
    )
    return result.scalar_one()
```

Add `from datetime import UTC, datetime, time` and `from uuid import UUID, uuid4` to the imports (the first import line becomes `from datetime import UTC, datetime, time`). Run `uv run ruff format tests` afterwards, the long lines above are not pre-formatted.

Extend `_truncate` in `tests/conftest.py`:

```python
text(
    "TRUNCATE audit_log, availability_windows, share_link_events, trainer_player_links, "
    "share_links, player_profiles, coach_profiles, trainer_profiles, one_time_tokens, "
    "refresh_tokens, profiles, users CASCADE"
)
```

**Step 2: Run to verify failure**

Run: `uv run pytest tests/integration/test_migrations.py -q`
Expected: FAIL (`relation "share_links" does not exist`, missing tables).

**Step 3: Write the migration** `src/db/migrations/versions/0002_profile_graph.py`

```python
"""profile graph: trainer/coach/player profiles, links, share links, availability

Revision ID: 0002
Revises: 0001
"""

from datetime import datetime
from os import environ
from re import fullmatch

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

_USER_FK = "users.id"


def _timestamps() -> list[sa.Column[datetime]]:
    return [
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    ]


def _user_fk(table: str, column: str) -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(
        [column], [_USER_FK], name=f"fk_{table}_{column}_users", ondelete="RESTRICT"
    )


def _in_check(column: str, values: tuple[str, ...], table: str, name: str) -> sa.CheckConstraint:
    quoted = ",".join(f"'{value}'" for value in values)
    return sa.CheckConstraint(f"{column} IN ({quoted})", name=f"ck_{table}_{name}")


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS btree_gist")
    op.execute("CREATE TYPE timerange AS RANGE (subtype = time)")  # G-09

    op.create_table(
        "trainer_profiles",
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("business_name", sa.String(200), nullable=False),
        sa.Column("slug", sa.String(80), nullable=False),
        sa.Column("logo_key", sa.String(255), nullable=True),
        *_timestamps(),
        sa.PrimaryKeyConstraint("user_id", name="pk_trainer_profiles"),
        _user_fk("trainer_profiles", "user_id"),
        sa.UniqueConstraint("slug", name="uq_trainer_profiles_slug"),
    )

    op.create_table(
        "coach_profiles",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("trainer_id", sa.Uuid(), nullable=False),
        sa.Column("bio", sa.Text(), nullable=True),
        sa.Column("credentials", sa.Text(), nullable=True),
        sa.Column(
            "certifications",
            postgresql.JSONB(),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("is_public", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column(
            "joined_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        *_timestamps(),
        sa.PrimaryKeyConstraint("id", name="pk_coach_profiles"),
        _user_fk("coach_profiles", "user_id"),
        _user_fk("coach_profiles", "trainer_id"),
    )
    op.create_index(
        "uq_coach_one_active_trainer",
        "coach_profiles",
        ["user_id"],
        unique=True,
        postgresql_where=sa.text("is_active"),
    )
    op.create_index("ix_coach_profiles_trainer_active", "coach_profiles", ["trainer_id", "is_active"])

    op.create_table(
        "player_profiles",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("owner_user_id", sa.Uuid(), nullable=False),
        sa.Column("login_user_id", sa.Uuid(), nullable=True),
        sa.Column("display_name", sa.String(100), nullable=False),
        sa.Column("birth_date", sa.Date(), nullable=True),
        sa.Column("gender", sa.String(32), nullable=True),
        sa.Column("skill_level", sa.Text(), nullable=True),
        sa.Column("school", sa.String(255), nullable=True),
        sa.Column("jersey_number", sa.SmallInteger(), nullable=True),
        sa.Column("is_dependent", sa.Boolean(), nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("emergency_contact", postgresql.JSONB(), nullable=True),
        sa.Column(
            "token_spend_requires_approval",
            sa.Boolean(),
            server_default=sa.text("true"),
            nullable=False,
        ),
        *_timestamps(),
        sa.PrimaryKeyConstraint("id", name="pk_player_profiles"),
        _user_fk("player_profiles", "owner_user_id"),
        _user_fk("player_profiles", "login_user_id"),
        sa.UniqueConstraint("login_user_id", name="uq_player_profiles_login_user_id"),
        _in_check("gender", ("male", "female", "other"), "player_profiles", "gender"),
        sa.CheckConstraint(
            "jersey_number IS NULL OR jersey_number BETWEEN 0 AND 99",
            name="ck_player_profiles_jersey",
        ),
    )
    op.create_index("ix_player_profiles_owner", "player_profiles", ["owner_user_id"])

    op.create_table(
        "share_links",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("code", sa.String(32), nullable=False),
        sa.Column("trainer_id", sa.Uuid(), nullable=False),
        sa.Column("created_by", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("target_email", postgresql.CITEXT(), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("max_uses", sa.Integer(), nullable=True),
        sa.Column("use_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        *_timestamps(),
        sa.PrimaryKeyConstraint("id", name="pk_share_links"),
        _user_fk("share_links", "trainer_id"),
        _user_fk("share_links", "created_by"),
        sa.UniqueConstraint("code", name="uq_share_links_code"),
        _in_check("kind", ("player_static", "coach_unique"), "share_links", "kind"),
        sa.CheckConstraint(
            "(kind = 'player_static' AND expires_at IS NULL AND max_uses IS NULL "
            "AND target_email IS NULL) OR "
            "(kind = 'coach_unique' AND expires_at IS NOT NULL AND max_uses = 1 "
            "AND target_email IS NOT NULL)",
            name="ck_share_links_kind_shape",
        ),
        sa.CheckConstraint(
            "use_count >= 0 AND (max_uses IS NULL OR use_count <= max_uses)",
            name="ck_share_links_use_count",
        ),
    )
    op.create_index("ix_share_links_trainer", "share_links", ["trainer_id", "created_at"])

    op.create_table(
        "trainer_player_links",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("trainer_id", sa.Uuid(), nullable=False),
        sa.Column("player_profile_id", sa.Uuid(), nullable=False),
        sa.Column("source", sa.String(32), nullable=False),
        sa.Column("share_link_id", sa.Uuid(), nullable=True),
        sa.Column("linked_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        *_timestamps(),
        sa.PrimaryKeyConstraint("id", name="pk_trainer_player_links"),
        _user_fk("trainer_player_links", "trainer_id"),
        sa.ForeignKeyConstraint(
            ["player_profile_id"],
            ["player_profiles.id"],
            name="fk_trainer_player_links_player_profile_id_player_profiles",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["share_link_id"],
            ["share_links.id"],
            name="fk_trainer_player_links_share_link_id_share_links",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint("trainer_id", "player_profile_id", name="uq_tpl_trainer_player"),
        _in_check("source", ("share_link", "parent"), "trainer_player_links", "source"),
        _in_check("status", ("active", "inactive"), "trainer_player_links", "status"),
    )
    op.create_index("ix_tpl_trainer_status", "trainer_player_links", ["trainer_id", "status"])
    op.create_index("ix_tpl_player_status", "trainer_player_links", ["player_profile_id", "status"])

    op.create_table(
        "share_link_events",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("share_link_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ua_hash", sa.String(64), nullable=True),
        sa.Column("ip_hash", sa.String(64), nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_share_link_events"),
        sa.ForeignKeyConstraint(
            ["share_link_id"],
            ["share_links.id"],
            name="fk_share_link_events_share_link_id_share_links",
            ondelete="RESTRICT",
        ),
        _in_check("kind", ("opened", "registered"), "share_link_events", "kind"),
    )
    op.create_index("ix_share_link_events_link", "share_link_events", ["share_link_id", "occurred_at"])

    op.create_table(
        "availability_windows",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("subject_type", sa.String(32), nullable=False),
        sa.Column("subject_id", sa.Uuid(), nullable=False),
        sa.Column("weekday", sa.SmallInteger(), nullable=False),
        sa.Column("start_time", sa.Time(), nullable=False),
        sa.Column("end_time", sa.Time(), nullable=False),
        sa.Column("is_available", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        *_timestamps(),
        sa.PrimaryKeyConstraint("id", name="pk_availability_windows"),
        _in_check("subject_type", ("player", "coach"), "availability_windows", "subject_type"),
        sa.CheckConstraint("weekday BETWEEN 0 AND 6", name="ck_availability_windows_weekday"),
        sa.CheckConstraint("start_time < end_time", name="ck_availability_windows_time_order"),
    )
    op.execute(
        "ALTER TABLE availability_windows ADD CONSTRAINT ex_availability_no_overlap "
        "EXCLUDE USING gist (subject_type WITH =, subject_id WITH =, weekday WITH =, "
        "timerange(start_time, end_time, '[)') WITH &&)"
    )
    op.create_index(
        "ix_availability_subject", "availability_windows", ["subject_type", "subject_id"]
    )

    _grant_app_role()


def downgrade() -> None:
    for table in (
        "availability_windows",
        "share_link_events",
        "trainer_player_links",
        "share_links",
        "player_profiles",
        "coach_profiles",
        "trainer_profiles",
    ):
        op.drop_table(table)
    op.execute("DROP TYPE timerange")  # btree_gist stays: other objects may rely on it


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

**Step 4: Run to verify pass**

Run: `uv run ruff format . && uv run pytest tests/integration/test_migrations.py -q`
Expected: PASS including `matches_orm_metadata` and the downgrade/upgrade roundtrip. If `matches_orm_metadata` reports a diff on `availability_windows`, fix the model, not the migration (the exclusion constraint itself is not compared by Alembic; a diff points at a column type or index).

**Step 5: Commit**

```bash
git add src/db tests
git commit -m "feat(db): add 0002 profile graph migration with GiST availability constraint (TASK-001 P2)"
```

---

### Task 4: Test factories and an e2e login helper

**Files:**
- Modify: `tests/helpers.py`, `tests/e2e/conftest.py`
- Test: exercised by every later task (a smoke test below proves the factories)

**Step 1: Write the failing smoke test** `tests/integration/test_factories.py`

```python
from pytest import mark
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.security import PasswordHasher
from src.models.enums import LinkStatus, Role
from tests.fakes.clock import FrozenClock
from tests.helpers import (
    create_coach,
    create_player_profile,
    create_share_link,
    create_trainer,
    create_user,
    link_player,
)

pytestmark = mark.integration


async def test__factories__build_a_linked_graph(
    db_session: AsyncSession, hasher: PasswordHasher, clock: FrozenClock
) -> None:
    trainer = await create_trainer(db_session, hasher, slug="acme")
    parent = await create_user(db_session, hasher, email="parent@example.com", role=Role.PLAYER)
    profile = await create_player_profile(db_session, parent)
    link = await link_player(db_session, trainer, profile, linked_at=clock.now())
    coach, coach_profile = await create_coach(db_session, hasher, trainer)
    share = await create_share_link(db_session, trainer)

    assert (link.status, coach.role, coach_profile.trainer_id) == (
        LinkStatus.ACTIVE,
        Role.COACH,
        trainer.id,
    )
    assert share.trainer_id == trainer.id
```

Run: `uv run pytest tests/integration/test_factories.py -q`
Expected: FAIL with `ImportError: cannot import name 'create_coach'`.

**Step 2: Implement the factories** (append to `tests/helpers.py`; add imports `from datetime import date`, `from src.models.enums import LinkSource, LinkStatus, ShareLinkKind`, `from src.models.identity import CoachProfile` is in profiles: `from src.models.profiles import CoachProfile, PlayerProfile, ShareLink, TrainerPlayerLink, TrainerProfile`, and `from secrets import token_urlsafe`)

```python
async def create_trainer(
    session: AsyncSession,
    hasher: PasswordHasher,
    *,
    email: str = "trainer@example.com",
    slug: str = "acme",
    business_name: str = "Acme Tennis",
    status: UserStatus = UserStatus.ACTIVE,
) -> User:
    trainer = await create_user(
        session, hasher, email=email, role=Role.TRAINER, status=status, email_verified=True
    )
    async with session.begin():
        session.add(TrainerProfile(user_id=trainer.id, business_name=business_name, slug=slug))
    return trainer


async def create_coach(
    session: AsyncSession,
    hasher: PasswordHasher,
    trainer: User,
    *,
    email: str = "coach@example.com",
    is_active: bool = True,
) -> tuple[User, CoachProfile]:
    coach = await create_user(session, hasher, email=email, role=Role.COACH, email_verified=True)
    row = CoachProfile(id=uuid7(), user_id=coach.id, trainer_id=trainer.id, is_active=is_active)
    async with session.begin():
        session.add(row)
    return coach, row


async def create_player_profile(
    session: AsyncSession,
    owner: User,
    *,
    display_name: str = "Alex Doe",
    is_dependent: bool = False,
    login_user: User | None = None,
    birth_date: date | None = None,
) -> PlayerProfile:
    profile = PlayerProfile(
        id=uuid7(),
        owner_user_id=owner.id,
        login_user_id=login_user.id if login_user else None,
        display_name=display_name,
        birth_date=birth_date,
        is_dependent=is_dependent,
    )
    async with session.begin():
        session.add(profile)
    return profile


async def link_player(
    session: AsyncSession,
    trainer: User,
    profile: PlayerProfile,
    *,
    status: LinkStatus = LinkStatus.ACTIVE,
    linked_at: datetime,
) -> TrainerPlayerLink:
    link = TrainerPlayerLink(
        id=uuid7(),
        trainer_id=trainer.id,
        player_profile_id=profile.id,
        source=LinkSource.PARENT,
        linked_at=linked_at,
        status=status,
    )
    async with session.begin():
        session.add(link)
    return link


async def create_share_link(
    session: AsyncSession,
    trainer: User,
    *,
    kind: ShareLinkKind = ShareLinkKind.PLAYER_STATIC,
    target_email: str | None = None,
    expires_at: datetime | None = None,
    use_count: int = 0,
    is_active: bool = True,
) -> ShareLink:
    coach_only = kind is ShareLinkKind.COACH_UNIQUE
    link = ShareLink(
        id=uuid7(),
        code=token_urlsafe(16),
        trainer_id=trainer.id,
        created_by=trainer.id,
        kind=kind,
        target_email=target_email,
        expires_at=expires_at,
        max_uses=1 if coach_only else None,
        use_count=use_count,
        is_active=is_active,
    )
    async with session.begin():
        session.add(link)
    return link
```

`create_share_link` defaults to `player_static` (no expiry, no max uses) so it satisfies the CHECK constraint. For `coach_unique` pass `expires_at` and `target_email`.

`tests/e2e/conftest.py` (append):

```python
async def login(client: AsyncClient, identifier: str, password: str = STRONG_PASSWORD) -> dict[str, str]:
    """POST /auth/login and return the AuthResponse JSON (access_token, refresh_token, ...)."""
    response = await client.post(
        "/api/v1/auth/login", json={"identifier": identifier, "password": password}
    )
    assert response.status_code == HTTPStatus.OK, response.text
    tokens: dict[str, str] = response.json()
    return tokens
```

with imports `from http import HTTPStatus` and `from tests.conftest import STRONG_PASSWORD`.

**Step 3: Run**

Run: `uv run ruff format . && uv run pytest tests/integration/test_factories.py -q`
Expected: PASS.

**Step 4: Commit**

```bash
git add tests
git commit -m "test: add profile-graph factories and e2e login helper (TASK-001 P2)"
```

---

# Phase B: Tenancy and switch-context

### Task 5: Link-based `TenantContextService`

**Files:**
- Create: `src/repositories/tenancy.py`, `tests/integration/test_tenancy.py`
- Modify: `src/services/tenancy.py`, `src/services/factory.py:35`, `src/api/deps.py:195`
- Delete: `tests/unit/test_tenancy.py` (encodes the P1 deny-by-default rules; replaced by the integration test)

**Step 1: Write the failing tests** `tests/integration/test_tenancy.py`

```python
from pytest import mark
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.security import PasswordHasher
from src.models.enums import LinkStatus, Role, UserStatus
from src.repositories.tenancy import TenancyRepository
from src.services.tenancy import TenantContextService
from tests.fakes.clock import FrozenClock
from tests.helpers import (
    at,
    create_coach,
    create_player_profile,
    create_trainer,
    create_user,
    link_player,
    read,
)

pytestmark = mark.integration


def _service(session: AsyncSession) -> TenantContextService:
    return TenantContextService(TenancyRepository(session))


async def test__tenancy__player_default_is_most_recently_linked_active_trainer(
    db_session: AsyncSession, hasher: PasswordHasher, clock: FrozenClock
) -> None:
    old = await create_trainer(db_session, hasher, email="old@example.com", slug="old")
    new = await create_trainer(db_session, hasher, email="new@example.com", slug="new")
    player = await create_user(db_session, hasher, email="p@example.com")
    own = await create_player_profile(db_session, player)
    await link_player(db_session, old, own, linked_at=at(clock.now(), days=-2))
    await link_player(db_session, new, own, linked_at=at(clock.now(), days=-1))

    default = await read(db_session, lambda _: _service(db_session).default_trainer_id(player))

    assert default == new.id


async def test__tenancy__inactive_link_and_inactive_trainer_give_no_context(
    db_session: AsyncSession, hasher: PasswordHasher, clock: FrozenClock
) -> None:
    gone = await create_trainer(db_session, hasher, email="a@example.com", slug="a")
    paused = await create_trainer(
        db_session, hasher, email="b@example.com", slug="b", status=UserStatus.INACTIVE
    )
    player = await create_user(db_session, hasher, email="p@example.com")
    own = await create_player_profile(db_session, player)
    await link_player(db_session, gone, own, status=LinkStatus.INACTIVE, linked_at=clock.now())
    await link_player(db_session, paused, own, linked_at=clock.now())
    service = _service(db_session)

    result = await read(
        db_session,
        lambda _: _all(
            service.default_trainer_id(player),
            service.is_valid(player, gone.id),
            service.is_valid(player, paused.id),
        ),
    )

    assert result == [None, False, False]


async def test__tenancy__dependent_links_do_not_give_the_parent_a_context(
    db_session: AsyncSession, hasher: PasswordHasher, clock: FrozenClock
) -> None:
    trainer = await create_trainer(db_session, hasher)
    parent = await create_user(db_session, hasher, email="parent@example.com")
    await create_player_profile(db_session, parent)  # own profile, not linked
    child_profile = await create_player_profile(
        db_session, parent, display_name="Kid", is_dependent=True
    )
    await link_player(db_session, trainer, child_profile, linked_at=clock.now())
    service = _service(db_session)

    valid = await read(db_session, lambda _: service.is_valid(parent, trainer.id))

    assert valid is False


async def test__tenancy__child_login_is_valid_only_for_its_own_profile_links(
    db_session: AsyncSession, hasher: PasswordHasher, clock: FrozenClock
) -> None:
    trainer_a = await create_trainer(db_session, hasher, email="a@example.com", slug="a")
    trainer_b = await create_trainer(db_session, hasher, email="b@example.com", slug="b")
    parent = await create_user(db_session, hasher, email="parent@example.com")
    child = await create_user(db_session, hasher, email="child@example.com", username="kid")
    kid = await create_player_profile(
        db_session, parent, display_name="Kid", is_dependent=True, login_user=child
    )
    sibling = await create_player_profile(
        db_session, parent, display_name="Sib", is_dependent=True
    )
    await link_player(db_session, trainer_a, kid, linked_at=clock.now())
    await link_player(db_session, trainer_b, sibling, linked_at=clock.now())
    service = _service(db_session)

    result = await read(
        db_session,
        lambda _: _all(service.is_valid(child, trainer_a.id), service.is_valid(child, trainer_b.id)),
    )

    assert result == [True, False]


async def test__tenancy__coach_context_follows_the_active_coach_row(
    db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    trainer = await create_trainer(db_session, hasher)
    coach, _ = await create_coach(db_session, hasher, trainer)
    benched, _ = await create_coach(
        db_session, hasher, trainer, email="benched@example.com", is_active=False
    )
    service = _service(db_session)

    result = await read(
        db_session,
        lambda _: _all(
            service.default_trainer_id(coach),
            service.is_valid(coach, trainer.id),
            service.default_trainer_id(benched),
            service.is_valid(benched, trainer.id),
        ),
    )

    assert result == [trainer.id, True, None, False]


async def test__tenancy__trainer_admin_and_null_tenant_rules(
    db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    trainer = await create_trainer(db_session, hasher)
    admin = await create_user(db_session, hasher, email="admin@example.com", role=Role.SUPER_ADMIN)
    player = await create_user(db_session, hasher, email="p@example.com")
    service = _service(db_session)

    result = await read(
        db_session,
        lambda _: _all(
            service.default_trainer_id(trainer),
            service.default_trainer_id(admin),
            service.is_valid(trainer, trainer.id),
            service.is_valid(trainer, None),
            service.is_valid(admin, trainer.id),
            service.is_valid(admin, None),
            service.is_valid(player, None),
        ),
    )

    assert result == [trainer.id, None, True, False, False, True, True]


async def _all[T](*calls: Awaitable[T]) -> list[T]:
    return [await call for call in calls]
```

Add `from collections.abc import Awaitable` to the imports. Delete `tests/unit/test_tenancy.py` with `git rm`.

**Step 2: Run to verify failure**

Run: `uv run pytest tests/integration/test_tenancy.py -q`
Expected: FAIL (`ModuleNotFoundError: src.repositories.tenancy`).

**Step 3: Implement**

`src/repositories/tenancy.py`:

```python
from uuid import UUID

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from src.models.enums import LinkStatus, UserStatus
from src.models.identity import User
from src.models.profiles import CoachProfile, PlayerProfile, TrainerPlayerLink


class TenancyRepository:
    """Read side of tenant validity. A trainer must be ACTIVE for any context under it."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def player_trainer_ids(self, user_id: UUID) -> list[UUID]:
        """Trainers with an active link on the user's own profile, most recently linked first."""
        result = await self._session.execute(
            select(TrainerPlayerLink.trainer_id)
            .join(PlayerProfile, PlayerProfile.id == TrainerPlayerLink.player_profile_id)
            .join(User, User.id == TrainerPlayerLink.trainer_id)
            .where(
                TrainerPlayerLink.status == LinkStatus.ACTIVE,
                PlayerProfile.is_active.is_(True),
                User.status == UserStatus.ACTIVE,
                own_profile_clause(user_id),
            )
            .group_by(TrainerPlayerLink.trainer_id)
            .order_by(func.max(TrainerPlayerLink.linked_at).desc())
        )
        return list(result.scalars())

    async def coach_trainer_id(self, user_id: UUID) -> UUID | None:
        result = await self._session.execute(
            select(CoachProfile.trainer_id)
            .join(User, User.id == CoachProfile.trainer_id)
            .where(
                CoachProfile.user_id == user_id,
                CoachProfile.is_active.is_(True),
                User.status == UserStatus.ACTIVE,
            )
        )
        return result.scalar_one_or_none()


def own_profile_clause(user_id: UUID) -> ColumnElement[bool]:
    """Decision P2-D11: the adult's own profile, or the profile a child logs in as."""
    return or_(
        and_(PlayerProfile.owner_user_id == user_id, PlayerProfile.is_dependent.is_(False)),
        PlayerProfile.login_user_id == user_id,
    )
```

`src/services/tenancy.py` (replace body):

```python
from uuid import UUID

from src.models.enums import Role
from src.models.identity import User
from src.repositories.tenancy import TenancyRepository


class TenantContextService:
    """Single place that answers "may this user act under that trainer?" (decision A5)."""

    def __init__(self, links: TenancyRepository) -> None:
        self._links = links

    async def default_trainer_id(self, user: User) -> UUID | None:
        match user.role:
            case Role.TRAINER:
                return user.id
            case Role.PLAYER:
                trainer_ids = await self._links.player_trainer_ids(user.id)
                return trainer_ids[0] if trainer_ids else None
            case Role.COACH:
                return await self._links.coach_trainer_id(user.id)
            case _:
                return None

    async def is_valid(self, user: User, trainer_id: UUID | None) -> bool:
        if user.role is Role.TRAINER:
            return trainer_id == user.id
        if trainer_id is None:
            return user.role in (Role.SUPER_ADMIN, Role.PLAYER, Role.COACH)
        if user.role is Role.PLAYER:
            return trainer_id in await self._links.player_trainer_ids(user.id)
        if user.role is Role.COACH:
            return trainer_id == await self._links.coach_trainer_id(user.id)
        return False
```

Wiring: in `src/services/factory.py` `build_auth_service` use `tenancy=TenantContextService(TenancyRepository(session))` (import the repository). In `src/api/deps.py` `_load_state` use `TenantContextService(TenancyRepository(session)).is_valid(user, trainer_id)` (same import).

**Step 4: Run the whole suite** (the change touches login defaults and principal loading)

Run: `uv run ruff format . && uv run pytest -q`
Expected: PASS. A P1 e2e test that logged in a player with a tenant claim and expected `context_valid=False` still passes because the player has no links.

**Step 5: Commit**

```bash
git add -A
git commit -m "feat(tenancy): validate tenant contexts through trainer-player and coach links (TASK-001 P2)"
```

---

### Task 6: `SessionService` supports context switching

The switch re-uses the refresh rotation. Three changes: a family check, a `switch_to` override, and replay that reports the successor's tenant (a replayed switch must not hand back the old tenant).

**Files:**
- Modify: `src/services/sessions.py:84-180`
- Test: `tests/integration/test_sessions.py` (append)

**Step 1: Write the failing tests** (append; add `from uuid import uuid4` and `from tests.helpers import create_trainer` to the imports)

```python
async def test__sessions__switch_to_stores_new_tenant_on_successor(
    db_session: AsyncSession, sessions: SessionService, hasher: PasswordHasher
) -> None:
    _, issued = await _issue(db_session, sessions, hasher)
    target = uuid4()

    async with db_session.begin():
        outcome = await sessions.rotate(
            issued.refresh_token, ctx=_CTX, guard=_allow, switch_to=target
        )

    assert isinstance(outcome, Rotated) and outcome.trainer_id == target
    successor = await read(
        db_session,
        lambda s: RefreshTokenRepository(s).get_by_hash(hash_token(outcome.refresh_token)),
    )
    assert successor is not None and successor.trainer_id == target


async def test__sessions__foreign_family_is_invalid_and_leaves_token_usable(
    db_session: AsyncSession, sessions: SessionService, hasher: PasswordHasher
) -> None:
    _, issued = await _issue(db_session, sessions, hasher)

    async with db_session.begin():
        outcome = await sessions.rotate(
            issued.refresh_token, ctx=_CTX, guard=_allow, family_id=uuid4()
        )

    row = await read(
        db_session,
        lambda s: RefreshTokenRepository(s).get_by_hash(hash_token(issued.refresh_token)),
    )
    assert isinstance(outcome, RotationInvalid)
    assert row is not None and row.consumed_at is None and row.revoked_at is None


async def test__sessions__replay_of_a_switch_reports_the_successor_tenant_and_guards_it(
    db_session: AsyncSession, sessions: SessionService, hasher: PasswordHasher
) -> None:
    _, issued = await _issue(db_session, sessions, hasher)
    target = uuid4()
    seen: list[object] = []

    async def record(token: RefreshToken) -> bool:
        seen.append(token.trainer_id)
        return True

    async with db_session.begin():
        await sessions.rotate(issued.refresh_token, ctx=_CTX, guard=_allow, switch_to=target)
    async with db_session.begin():
        replay = await sessions.rotate(
            issued.refresh_token, ctx=_CTX, guard=record, switch_to=target
        )

    assert isinstance(replay, Replayed) and replay.trainer_id == target
    assert seen == [target]  # the guard judged the successor, not the consumed token
```

Add `RefreshToken` to the imports (`from src.models.identity import RefreshToken, User`).

**Step 2:** Run `uv run pytest tests/integration/test_sessions.py -q`. Expected: FAIL (`unexpected keyword argument 'switch_to'`).

**Step 3: Implement.** Replace `rotate`, `_handle_consumed` and `_try_replay` in `src/services/sessions.py`:

```python
    async def rotate(
        self,
        presented: str,
        *,
        ctx: RequestContext,
        guard: RefreshGuard,
        family_id: UUID | None = None,
        switch_to: UUID | None = None,
    ) -> RotationOutcome:
        """`family_id` pins the token to the caller's session; `switch_to` re-targets the tenant."""
        now = self._clock.now()
        row = await self._tokens.get_by_hash_for_update(hash_token(presented))
        is_foreign_family = row is not None and family_id is not None and row.family_id != family_id
        if row is None or row.revoked_at is not None or row.expires_at <= now or is_foreign_family:
            return RotationInvalid()
        if row.consumed_at is not None:
            return await self._handle_consumed(row, presented, now, ctx, guard)
        if not await guard(row):
            return RotationInvalid()
        trainer_id = switch_to if switch_to is not None else row.trainer_id
        successor_id, successor_plaintext = self._new_refresh_row(
            row.user_id, row.family_id, trainer_id, ctx
        )
        await self._tokens.flush()
        row.consumed_at = now
        row.successor_id = successor_id
        row.grace_ciphertext = encrypt_grace(presented, successor_plaintext)
        return Rotated(row.user_id, row.family_id, trainer_id, successor_plaintext)

    async def _handle_consumed(
        self,
        row: RefreshToken,
        presented: str,
        now: datetime,
        ctx: RequestContext,
        guard: RefreshGuard,
    ) -> RotationOutcome:
        replay = await self._try_replay(row, presented, now)
        if replay is not None:
            replayed, successor = replay
            if await guard(successor):
                return replayed
            # A legitimate retry the guard refuses (user disabled, link removed) is not theft:
            # revoke, but do not raise a reuse signal for security monitoring.
            await self._tokens.revoke_family(row.family_id, now)
            return RotationInvalid()
        await self._tokens.revoke_family(row.family_id, now)
        self._audit.record(
            "refresh.reuse_detected",
            actor_user_id=row.user_id,
            target_type="refresh_family",
            target_id=row.family_id,
            ctx=ctx,
        )
        return RotationReuse(row.user_id)

    async def _try_replay(
        self, row: RefreshToken, presented: str, now: datetime
    ) -> tuple[Replayed, RefreshToken] | None:
        if (
            row.consumed_at is None
            or now - row.consumed_at > self._grace
            or row.grace_ciphertext is None
            or row.successor_id is None
        ):
            return None
        successor = await self._tokens.get_by_id(row.successor_id)
        plaintext = decrypt_grace(presented, row.grace_ciphertext)
        if (
            successor is None
            or plaintext is None
            or successor.consumed_at is not None
            or successor.revoked_at is not None
            or successor.expires_at <= now
        ):
            return None
        return Replayed(row.user_id, row.family_id, successor.trainer_id, plaintext), successor
```

**Step 4:** Run `uv run pytest tests/integration/test_sessions.py tests/integration/test_auth_service_sessions.py tests/e2e -q`. Expected: PASS (plain refresh keeps `successor.trainer_id == row.trainer_id`).

**Step 5: Commit**

```bash
git add -A
git commit -m "feat(sessions): family pinning and tenant override for refresh rotation (TASK-001 P2)"
```

---

### Task 7: `POST /auth/switch-context`

**Files:**
- Modify: `src/services/auth.py`, `src/api/v1/auth/schemas.py`, `src/api/v1/auth/routes.py`
- Test: `tests/e2e/test_switch_context.py`

**Step 1: Write the failing tests** `tests/e2e/test_switch_context.py`

```python
from http import HTTPStatus

from httpx import AsyncClient
from pytest import mark
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.security import AccessTokenCodec, PasswordHasher
from src.models.enums import LinkStatus, Role
from tests.e2e.conftest import bearer, login
from tests.fakes.clock import FrozenClock
from tests.helpers import (
    at,
    create_coach,
    create_player_profile,
    create_trainer,
    create_user,
    link_player,
)

pytestmark = mark.integration

_SWITCH = "/api/v1/auth/switch-context"
_REFRESH = "/api/v1/auth/refresh"


async def _player_with_two_trainers(
    session: AsyncSession, hasher: PasswordHasher, clock: FrozenClock
) -> tuple[User, User]:
    first = await create_trainer(session, hasher, email="t1@example.com", slug="t1")
    second = await create_trainer(session, hasher, email="t2@example.com", slug="t2")
    player = await create_user(session, hasher, email="p@example.com")
    own = await create_player_profile(session, player)
    await link_player(session, first, own, linked_at=at(clock.now(), days=-2))
    await link_player(session, second, own, linked_at=at(clock.now(), days=-1))
    return first, second


async def test__switch_context__login_defaults_to_latest_trainer_and_switch_rotates_pair(
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    clock: FrozenClock,
    codec: AccessTokenCodec,
) -> None:
    first, second = await _player_with_two_trainers(db_session, hasher, clock)
    tokens = await login(client, "p@example.com")

    response = await client.post(
        _SWITCH,
        json={"trainer_id": str(first.id), "refresh_token": tokens["refresh_token"]},
        headers=bearer(tokens["access_token"]),
    )

    body = response.json()
    assert tokens["trainer_id"] == str(second.id)
    assert response.status_code == HTTPStatus.OK
    assert body["trainer_id"] == str(first.id)
    assert codec.decode(body["access_token"]).trainer_id == first.id
    assert body["refresh_token"] != tokens["refresh_token"]
    refreshed = await client.post(_REFRESH, json={"refresh_token": body["refresh_token"]})
    assert refreshed.json()["trainer_id"] == str(first.id)
```

Add `from src.models.identity import User` to the imports. Continue the module:

```python
async def test__switch_context__retry_within_grace_returns_same_successor_for_new_tenant(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, clock: FrozenClock
) -> None:
    first, _ = await _player_with_two_trainers(db_session, hasher, clock)
    tokens = await login(client, "p@example.com")
    payload = {"trainer_id": str(first.id), "refresh_token": tokens["refresh_token"]}

    original = await client.post(_SWITCH, json=payload, headers=bearer(tokens["access_token"]))
    retry = await client.post(_SWITCH, json=payload, headers=bearer(tokens["access_token"]))

    assert retry.status_code == HTTPStatus.OK
    assert retry.json()["refresh_token"] == original.json()["refresh_token"]
    assert retry.json()["trainer_id"] == str(first.id)


async def test__switch_context__replay_for_a_different_trainer_is_refused(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, clock: FrozenClock
) -> None:
    first, second = await _player_with_two_trainers(db_session, hasher, clock)
    tokens = await login(client, "p@example.com")
    headers = bearer(tokens["access_token"])
    await client.post(
        _SWITCH, json={"trainer_id": str(first.id), "refresh_token": tokens["refresh_token"]}, headers=headers
    )

    other = await client.post(
        _SWITCH, json={"trainer_id": str(second.id), "refresh_token": tokens["refresh_token"]}, headers=headers
    )

    assert other.status_code == HTTPStatus.UNAUTHORIZED
    assert other.json()["error_code"] == "REFRESH_INVALID"


async def test__switch_context__unlinked_or_inactive_link_is_context_not_linked(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, clock: FrozenClock
) -> None:
    stranger = await create_trainer(db_session, hasher, email="s@example.com", slug="s")
    gone = await create_trainer(db_session, hasher, email="g@example.com", slug="g")
    player = await create_user(db_session, hasher, email="p@example.com")
    own = await create_player_profile(db_session, player)
    await link_player(db_session, gone, own, status=LinkStatus.INACTIVE, linked_at=clock.now())
    tokens = await login(client, "p@example.com")

    for trainer in (stranger, gone):
        response = await client.post(
            _SWITCH,
            json={"trainer_id": str(trainer.id), "refresh_token": tokens["refresh_token"]},
            headers=bearer(tokens["access_token"]),
        )
        assert response.status_code == HTTPStatus.NOT_FOUND
        assert response.json()["error_code"] == "CONTEXT_NOT_LINKED"


async def test__switch_context__refresh_token_of_another_session_is_401(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, clock: FrozenClock
) -> None:
    first, _ = await _player_with_two_trainers(db_session, hasher, clock)
    mine = await login(client, "p@example.com")
    other_session = await login(client, "p@example.com")

    response = await client.post(
        _SWITCH,
        json={"trainer_id": str(first.id), "refresh_token": other_session["refresh_token"]},
        headers=bearer(mine["access_token"]),
    )

    assert response.status_code == HTTPStatus.UNAUTHORIZED


async def test__switch_context__only_players_and_coaches_may_switch(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    trainer = await create_trainer(db_session, hasher)
    tokens = await login(client, trainer.email)

    response = await client.post(
        _SWITCH,
        json={"trainer_id": str(trainer.id), "refresh_token": tokens["refresh_token"]},
        headers=bearer(tokens["access_token"]),
    )

    assert response.status_code == HTTPStatus.FORBIDDEN


async def test__switch_context__coach_can_switch_to_own_trainer(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    trainer = await create_trainer(db_session, hasher)
    coach, _ = await create_coach(db_session, hasher, trainer)
    tokens = await login(client, coach.email)

    response = await client.post(
        _SWITCH,
        json={"trainer_id": str(trainer.id), "refresh_token": tokens["refresh_token"]},
        headers=bearer(tokens["access_token"]),
    )

    assert response.status_code == HTTPStatus.OK
    assert coach.role is Role.COACH
```

Run `uv run ruff format tests` after writing.

**Step 2:** Run `uv run pytest tests/e2e/test_switch_context.py -q`. Expected: FAIL (404 on the route).

**Step 3: Implement**

`src/api/v1/auth/schemas.py` (append; add `from uuid import UUID` is already imported):

```python
class SwitchContextRequest(StrictRequest):
    trainer_id: UUID
    refresh_token: str = _TOKEN
```

`src/services/auth.py`: add imports `Replayed` (`from src.services.sessions import IssuedTokens, Replayed, RotationInvalid, RotationReuse, SessionService`) and these methods (public before private, per project style, place `switch_context` after `logout`):

```python
    async def switch_context(
        self,
        *,
        user_id: UUID,
        family_id: UUID,
        presented: str,
        trainer_id: UUID,
        ctx: RequestContext,
    ) -> IssuedTokens:
        async with self._uow.begin():
            result = await self._switch_in_transaction(
                user_id, family_id, presented, trainer_id, ctx
            )
        # Raise only after commit so a reuse-triggered family revocation is persisted.
        if isinstance(result, DomainError):
            raise result
        return result

    async def _switch_in_transaction(
        self, user_id: UUID, family_id: UUID, presented: str, trainer_id: UUID, ctx: RequestContext
    ) -> IssuedTokens | DomainError:
        user = await self._users.get_by_id(user_id)
        if user is None or user.status is not UserStatus.ACTIVE:
            return DomainError(ErrorCode.UNAUTHENTICATED, "Authentication required.")
        if not await self._tenancy.is_valid(user, trainer_id):
            return DomainError(ErrorCode.CONTEXT_NOT_LINKED, "No active link to this trainer.")

        async def may_switch(_: RefreshToken) -> bool:
            return await self._tenancy.is_valid(user, trainer_id)  # re-checked on a grace replay

        outcome = await self._sessions.rotate(
            presented, ctx=ctx, guard=may_switch, family_id=family_id, switch_to=trainer_id
        )
        if isinstance(outcome, RotationReuse):
            return DomainError(ErrorCode.REFRESH_REUSE_DETECTED, "Session revoked. Sign in again.")
        # A replay that holds a different tenant is a different request, not a retry.
        if isinstance(outcome, RotationInvalid) or outcome.trainer_id != trainer_id:
            return DomainError(ErrorCode.REFRESH_INVALID, "Invalid refresh token.")
        return self._sessions.access_for(
            user,
            family_id=outcome.family_id,
            trainer_id=outcome.trainer_id,
            refresh_token=outcome.refresh_token,
        )
```

(`Replayed` import is not needed; drop it. The `RotationOutcome` union is `Rotated | Replayed | RotationInvalid | RotationReuse`, after the two checks mypy narrows to `Rotated | Replayed`, both having `.trainer_id`, `.family_id`, `.refresh_token`.)

`src/api/v1/auth/routes.py`: add the route (import `Role`, `require_role`, `SwitchContextRequest`):

```python
@router.post(
    "/switch-context",
    response_model=TokenPair,
    summary="Act under another linked trainer",
    operation_id="auth_switch_context",
    description="Replaces BOTH tokens. The presented refresh token must belong to this session.",
    responses=error_responses(
        ErrorCode.UNAUTHENTICATED,
        ErrorCode.REFRESH_INVALID,
        ErrorCode.REFRESH_REUSE_DETECTED,
        ErrorCode.FORBIDDEN,
        ErrorCode.CONTEXT_NOT_LINKED,
    ),
)
async def switch_context(
    body: SwitchContextRequest,
    principal: Annotated[Principal, Depends(require_role(Role.PLAYER, Role.COACH))],
    ctx: RequestContextDep,
    service: _AuthServiceDep,
) -> TokenPair:
    tokens = await service.switch_context(
        user_id=principal.user_id,
        family_id=principal.family_id,
        presented=body.refresh_token,
        trainer_id=body.trainer_id,
        ctx=ctx,
    )
    return to_token_pair(tokens)
```

**Step 4:** Run `uv run pytest tests/e2e/test_switch_context.py -q && uv run mypy src tests`. Expected: PASS.

**Step 5: Commit**

```bash
git add -A
git commit -m "feat(auth): add POST /auth/switch-context rotating the pair per tenant (TASK-001 P2)"
```

---

### Task 8: `IntegrityError` translation in `UnitOfWork`

Design: constraint violations become contract errors by constraint name (`brainstorm-design.md` Error Handling), never by pre-checks.

**Files:**
- Create: `src/db/errors.py`, `tests/unit/test_db_errors.py`
- Modify: `src/db/session.py:30-44`
- Test: `tests/integration/test_unit_of_work.py` (append)

**Step 1: Write the failing tests**

`tests/unit/test_db_errors.py`:

```python
from pytest import mark
from sqlalchemy.exc import IntegrityError

from src.core.errors import ErrorCode
from src.db.errors import translate_integrity_error


@mark.parametrize(
    ("constraint", "expected"),
    [
        ("uq_users_email", ErrorCode.EMAIL_TAKEN),
        ("uq_users_username", ErrorCode.USERNAME_TAKEN),
        ("uq_trainer_profiles_slug", ErrorCode.SLUG_TAKEN),
        ("uq_coach_one_active_trainer", ErrorCode.COACH_ALREADY_ASSIGNED),
        ("ex_availability_no_overlap", ErrorCode.OVERLAPPING_WINDOWS),
        ("ck_availability_windows_time_order", ErrorCode.VALIDATION_ERROR),
    ],
)
def test__translate_integrity_error__maps_known_constraints(
    constraint: str, expected: ErrorCode
) -> None:
    original = Exception(f'duplicate key value violates unique constraint "{constraint}"')

    error = translate_integrity_error(IntegrityError("INSERT", {}, original))

    assert error is not None and error.code is expected


def test__translate_integrity_error__unknown_constraint_is_not_translated() -> None:
    original = Exception('violates foreign key constraint "fk_something"')

    assert translate_integrity_error(IntegrityError("INSERT", {}, original)) is None


def test__translate_integrity_error__message_never_echoes_row_values() -> None:
    original = Exception(
        'duplicate key value violates unique constraint "uq_users_email"\n'
        "DETAIL: Key (email)=(someone@example.com) already exists."
    )

    error = translate_integrity_error(IntegrityError("INSERT", {}, original))

    assert error is not None and "someone@example.com" not in error.message
```

Append to `tests/integration/test_unit_of_work.py` (add `from src.core.errors import DomainError, ErrorCode`):

```python
async def test__unit_of_work__translates_unique_violation_and_discards_jobs(
    db_session: AsyncSession,
) -> None:
    queue = InMemoryJobQueue()
    uow = UnitOfWork(db_session, queue)
    insert = text(
        "INSERT INTO users (id, email, password_hash, role, status) "
        "VALUES (gen_random_uuid(), 'dup@example.com', 'x', 'player', 'active')"
    )

    with raises(DomainError) as raised:
        async with uow.begin():
            queue.enqueue_after_commit(JobName.SEND_PASSWORD_RESET, job_id="j1", ott_id="o1")
            await db_session.execute(insert)
            await db_session.execute(insert)

    assert raised.value.code is ErrorCode.EMAIL_TAKEN
    assert queue.sent == [] and queue.pending == []
```

**Step 2:** Run both files. Expected: FAIL (`ModuleNotFoundError: src.db.errors`).

**Step 3: Implement**

`src/db/errors.py`:

```python
from re import compile as compile_pattern

from sqlalchemy.exc import IntegrityError

from src.core.errors import DomainError, ErrorCode

_CONSTRAINT_NAME = compile_pattern(r'constraint "([^"]+)"')
_BY_CONSTRAINT: dict[str, tuple[ErrorCode, str]] = {
    "uq_users_email": (ErrorCode.EMAIL_TAKEN, "Email is already in use."),
    "uq_users_username": (ErrorCode.USERNAME_TAKEN, "Username is already in use."),
    "uq_trainer_profiles_slug": (ErrorCode.SLUG_TAKEN, "Slug is already in use."),
    "uq_coach_one_active_trainer": (
        ErrorCode.COACH_ALREADY_ASSIGNED,
        "Coach is already active under a trainer.",
    ),
    "ex_availability_no_overlap": (
        ErrorCode.OVERLAPPING_WINDOWS,
        "Availability windows overlap.",
    ),
    "ck_availability_windows_time_order": (
        ErrorCode.VALIDATION_ERROR,
        "start_time must be before end_time.",
    ),
}


def translate_integrity_error(exc: IntegrityError) -> DomainError | None:
    """Only the constraint NAME is read; the DETAIL line carries row values (PII) and is dropped."""
    found = _CONSTRAINT_NAME.search(str(exc.orig))
    mapped = _BY_CONSTRAINT.get(found.group(1)) if found else None
    if mapped is None:
        return None
    code, message = mapped
    return DomainError(code, message)
```

`src/db/session.py`: import `IntegrityError` (`from sqlalchemy.exc import IntegrityError`) and `translate_integrity_error`; replace `begin`:

```python
    @asynccontextmanager
    async def begin(self) -> AsyncIterator[AsyncSession]:
        try:
            async with self._session.begin():
                yield self._session
        except IntegrityError as exc:
            self._queue.discard()
            translated = translate_integrity_error(exc)
            if translated is None:
                raise
            raise translated from exc
        except BaseException:
            self._queue.discard()
            raise
        await self._queue.flush()
```

**Step 4:** Run `uv run pytest tests/unit/test_db_errors.py tests/integration/test_unit_of_work.py -q`. Expected: PASS.

**Step 5: Commit**

```bash
git add -A
git commit -m "feat(db): translate constraint violations to contract errors in UnitOfWork (TASK-001 P2)"
```

---

# Phase C: Shared building blocks

### Task 9: Ports (`RsvpGateway`, `ObjectStorage`), stub adapters, fakes, shared fixtures

**Files:**
- Modify: `src/core/ports.py`, `src/api/state.py`, `src/api/lifespan.py`, `tests/conftest.py`, `tests/e2e/conftest.py`
- Create: `src/integrations/stub_gateways.py`, `tests/fakes/storage.py`, `tests/fakes/rsvp.py`, `tests/unit/test_stub_gateways.py`

**Step 1: Write the failing test** `tests/unit/test_stub_gateways.py`

```python
from datetime import timedelta
from uuid import uuid4

from pytest import raises

from src.core.errors import DomainError, ErrorCode
from src.integrations.stub_gateways import NoCommitmentsRsvpGateway, UnconfiguredObjectStorage


async def test__rsvp_stub__reports_no_commitments() -> None:
    gateway = NoCommitmentsRsvpGateway()

    assert await gateway.has_future_paid_commitments(
        player_profile_id=uuid4(), trainer_id=uuid4()
    ) is False


async def test__unconfigured_storage__fails_loudly_on_io_and_has_no_urls() -> None:
    storage = UnconfiguredObjectStorage()

    with raises(DomainError) as raised:
        await storage.presign_upload(
            key="k", content_type="image/png", size_bytes=1, expires_in=timedelta(minutes=1)
        )

    assert raised.value.code is ErrorCode.NOT_AVAILABLE
    assert storage.url_for("k") is None
```

Run it. Expected: FAIL (ImportError).

**Step 2: Implement.** `src/core/ports.py`, add imports `from collections.abc import Mapping`, `from dataclasses import dataclass`, `from datetime import timedelta`, `from uuid import UUID` and append:

```python
class RsvpGateway(Protocol):
    """Epic-02 boundary (decision P2-D6): blocks removing a dependent from a trainer."""

    async def has_future_paid_commitments(
        self, *, player_profile_id: UUID, trainer_id: UUID
    ) -> bool: ...


@dataclass(frozen=True)
class PresignedUpload:
    url: str
    headers: Mapping[str, str]
    expires_at: datetime


@dataclass(frozen=True)
class StoredObject:
    size_bytes: int
    head: bytes  # first bytes of the object, enough for a magic-number check


class ObjectStorage(Protocol):
    """File bytes never pass through this API (api spec, content type)."""

    async def presign_upload(
        self, *, key: str, content_type: str, size_bytes: int, expires_in: timedelta
    ) -> PresignedUpload: ...

    async def describe(self, key: str) -> StoredObject | None: ...

    async def scan(self, key: str) -> bool:
        """Virus-scan hook point (SEC-03). True means clean."""
        ...

    async def delete(self, key: str) -> None: ...

    def url_for(self, key: str) -> str | None: ...
```

Add `EmailTemplate.WELCOME`, `EMAIL_CHANGE` and `JobName.SEND_WELCOME_EMAIL`, `SEND_EMAIL_CHANGE` now so later tasks only use them:

```python
class JobName(StrEnum):
    SEND_PASSWORD_RESET = "send_password_reset"
    SEND_VERIFICATION_EMAIL = "send_verification_email"
    SEND_WELCOME_EMAIL = "send_welcome_email"
    SEND_EMAIL_CHANGE = "send_email_change"


class EmailTemplate(StrEnum):
    PASSWORD_RESET = "password_reset"
    EMAIL_VERIFICATION = "email_verification"
    WELCOME = "welcome"
    EMAIL_CHANGE = "email_change"
```

`src/integrations/stub_gateways.py`:

```python
from datetime import timedelta
from uuid import UUID

from src.core.errors import DomainError, ErrorCode
from src.core.ports import PresignedUpload, StoredObject


class NoCommitmentsRsvpGateway:
    """Until Epic-02 exists nothing can be booked, so nothing blocks a link removal."""

    async def has_future_paid_commitments(
        self, *, player_profile_id: UUID, trainer_id: UUID
    ) -> bool:
        return False


class UnconfiguredObjectStorage:
    """Decision P2-D5: no object store is chosen yet. Every I/O call is a 502."""

    async def presign_upload(
        self, *, key: str, content_type: str, size_bytes: int, expires_in: timedelta
    ) -> PresignedUpload:
        raise _not_available()

    async def describe(self, key: str) -> StoredObject | None:
        raise _not_available()

    async def scan(self, key: str) -> bool:
        raise _not_available()

    async def delete(self, key: str) -> None:
        raise _not_available()

    def url_for(self, key: str) -> str | None:
        return None


def _not_available() -> DomainError:
    return DomainError(ErrorCode.NOT_AVAILABLE, "Object storage is not configured.")
```

Fakes. `tests/fakes/rsvp.py`:

```python
from dataclasses import dataclass, field
from uuid import UUID


@dataclass
class FakeRsvpGateway:
    blocked: set[tuple[UUID, UUID]] = field(default_factory=set)  # (player_profile_id, trainer_id)

    async def has_future_paid_commitments(
        self, *, player_profile_id: UUID, trainer_id: UUID
    ) -> bool:
        return (player_profile_id, trainer_id) in self.blocked
```

`tests/fakes/storage.py`:

```python
from dataclasses import dataclass, field
from datetime import timedelta

from src.core.ports import PresignedUpload, StoredObject
from tests.fakes.clock import FrozenClock


@dataclass
class InMemoryObjectStorage:
    clock: FrozenClock
    objects: dict[str, bytes] = field(default_factory=dict)
    infected: set[str] = field(default_factory=set)
    deleted: list[str] = field(default_factory=list)

    def put(self, key: str, data: bytes) -> None:
        """What the browser's PUT to the presigned URL would have done."""
        self.objects[key] = data

    async def presign_upload(
        self, *, key: str, content_type: str, size_bytes: int, expires_in: timedelta
    ) -> PresignedUpload:
        return PresignedUpload(
            url=f"https://storage.test/{key}",
            headers={"Content-Type": content_type, "Content-Length": str(size_bytes)},
            expires_at=self.clock.now() + expires_in,
        )

    async def describe(self, key: str) -> StoredObject | None:
        data = self.objects.get(key)
        return None if data is None else StoredObject(size_bytes=len(data), head=data[:16])

    async def scan(self, key: str) -> bool:
        return key not in self.infected

    async def delete(self, key: str) -> None:
        self.objects.pop(key, None)
        self.deleted.append(key)

    def url_for(self, key: str) -> str | None:
        return f"https://cdn.test/{key}"
```

AppState: add two required fields before `engine`:

```python
    object_storage: ObjectStorage
    rsvp: RsvpGateway
```

(import both from `src.core.ports`) and a method used by the service builder (Task 12):

```python
    def service_deps(self) -> ServiceDeps:
        return ServiceDeps(
            clock=self.clock, settings=self.settings, hasher=self.hasher, codec=self.codec,
            redis=self.redis, storage=self.object_storage, rsvp=self.rsvp,
        )
```

`ServiceDeps` is defined in Task 12; add that method in Task 12, not now. Here only add the two fields.

`src/api/lifespan.py`: pass `object_storage=UnconfiguredObjectStorage()` and `rsvp=NoCommitmentsRsvpGateway()` into `AppState(...)`.

Shared fixtures: move `codec`, `redis`, `job_queue` from `tests/e2e/conftest.py` to `tests/conftest.py` (cut and paste, keep the bodies) and add:

```python
@fixture
def object_storage(clock: FrozenClock) -> InMemoryObjectStorage:
    return InMemoryObjectStorage(clock)


@fixture
def rsvp() -> FakeRsvpGateway:
    return FakeRsvpGateway()
```

`tests/e2e/conftest.py` `app_state` fixture gets `object_storage: InMemoryObjectStorage, rsvp: FakeRsvpGateway` parameters and passes `object_storage=object_storage, rsvp=rsvp`. `tests/integration/test_sessions.py` and `test_auth_service_sessions.py` define their own `codec`; module-level fixtures override the shared one, no change.

**Step 3:** Run `uv run ruff format . && uv run pytest -q && uv run mypy src tests`. Expected: PASS.

**Step 4: Commit**

```bash
git add -A
git commit -m "feat(ports): add RsvpGateway and ObjectStorage ports with stub adapters and fakes (TASK-001 P2)"
```

---

### Task 10: `GET /me/contexts`

**Files:**
- Modify: `src/repositories/tenancy.py`, `src/services/factory.py`, `src/api/deps.py` (provider), `src/api/v1/me/routes.py`, `src/api/v1/me/schemas.py`
- Create: `src/services/contexts.py`
- Test: `tests/e2e/test_me_contexts.py`

**Step 1: Write the failing test** `tests/e2e/test_me_contexts.py`

```python
from http import HTTPStatus

from httpx import AsyncClient
from pytest import mark
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.security import PasswordHasher
from src.models.enums import LinkStatus
from tests.e2e.conftest import bearer, login
from tests.fakes.clock import FrozenClock
from tests.helpers import (
    at,
    create_coach,
    create_player_profile,
    create_trainer,
    create_user,
    link_player,
)

pytestmark = mark.integration

_CONTEXTS = "/api/v1/me/contexts"


async def test__contexts__lists_one_entry_per_active_link_with_current_flag(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, clock: FrozenClock
) -> None:
    first = await create_trainer(
        db_session, hasher, email="t1@example.com", slug="first", business_name="First Club"
    )
    second = await create_trainer(
        db_session, hasher, email="t2@example.com", slug="second", business_name="Second Club"
    )
    dropped = await create_trainer(db_session, hasher, email="t3@example.com", slug="dropped")
    parent = await create_user(db_session, hasher, email="parent@example.com")
    own = await create_player_profile(db_session, parent)
    kid = await create_player_profile(db_session, parent, display_name="Kid", is_dependent=True)
    await link_player(db_session, first, own, linked_at=at(clock.now(), days=-2))
    await link_player(db_session, second, own, linked_at=at(clock.now(), days=-1))
    await link_player(db_session, second, kid, linked_at=at(clock.now(), days=-1))
    await link_player(
        db_session, dropped, own, status=LinkStatus.INACTIVE, linked_at=clock.now()
    )
    tokens = await login(client, "parent@example.com")

    response = await client.get(_CONTEXTS, headers=bearer(tokens["access_token"]))

    assert response.status_code == HTTPStatus.OK
    assert response.json() == {
        "items": [
            {
                "trainer_id": str(second.id),
                "business_name": "Second Club",
                "slug": "second",
                "logo_url": None,
                "is_current": True,
                "linked_player_profile_ids": sorted([str(own.id), str(kid.id)]),
            },
            {
                "trainer_id": str(first.id),
                "business_name": "First Club",
                "slug": "first",
                "logo_url": None,
                "is_current": False,
                "linked_player_profile_ids": [str(own.id)],
            },
        ]
    }


async def test__contexts__coach_has_one_context_with_no_profile_ids(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    trainer = await create_trainer(db_session, hasher, business_name="Acme Tennis")
    coach, _ = await create_coach(db_session, hasher, trainer)
    tokens = await login(client, coach.email)

    response = await client.get(_CONTEXTS, headers=bearer(tokens["access_token"]))

    assert response.json()["items"] == [
        {
            "trainer_id": str(trainer.id),
            "business_name": "Acme Tennis",
            "slug": "acme",
            "logo_url": None,
            "is_current": True,
            "linked_player_profile_ids": [],
        }
    ]


async def test__contexts__trainer_is_forbidden(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    trainer = await create_trainer(db_session, hasher)
    tokens = await login(client, trainer.email)

    response = await client.get(_CONTEXTS, headers=bearer(tokens["access_token"]))

    assert response.status_code == HTTPStatus.FORBIDDEN
```

Run it. Expected: FAIL (404).

**Step 2: Implement.**

`src/repositories/tenancy.py` add:

```python
@dataclass(frozen=True)
class TrainerContextRow:
    trainer_id: UUID
    business_name: str
    slug: str
    logo_key: str | None
```
(import `dataclass`, `TrainerProfile`) and methods:

```python
    async def trainer_rows(self, trainer_ids: Sequence[UUID]) -> dict[UUID, TrainerContextRow]:
        result = await self._session.execute(
            select(TrainerProfile).where(TrainerProfile.user_id.in_(trainer_ids))
        )
        return {
            row.user_id: TrainerContextRow(row.user_id, row.business_name, row.slug, row.logo_key)
            for row in result.scalars()
        }

    async def linked_profile_ids_by_trainer(self, user_id: UUID) -> dict[UUID, list[UUID]]:
        """Every active profile the user owns or logs in as, grouped by trainer."""
        result = await self._session.execute(
            select(TrainerPlayerLink.trainer_id, PlayerProfile.id)
            .join(PlayerProfile, PlayerProfile.id == TrainerPlayerLink.player_profile_id)
            .where(
                TrainerPlayerLink.status == LinkStatus.ACTIVE,
                PlayerProfile.is_active.is_(True),
                or_(PlayerProfile.owner_user_id == user_id, PlayerProfile.login_user_id == user_id),
            )
            .order_by(PlayerProfile.id)
        )
        grouped: dict[UUID, list[UUID]] = {}
        for trainer_id, profile_id in result.all():
            grouped.setdefault(trainer_id, []).append(profile_id)
        return grouped
```
(import `Sequence` from `collections.abc`.)

`src/services/contexts.py`:

```python
from dataclasses import dataclass
from uuid import UUID

from src.core.ports import ObjectStorage
from src.db.session import UnitOfWork
from src.models.enums import Role
from src.repositories.tenancy import TenancyRepository


@dataclass(frozen=True)
class ContextView:
    trainer_id: UUID
    business_name: str
    slug: str
    logo_url: str | None
    is_current: bool
    linked_player_profile_ids: list[UUID]


class ContextService:
    def __init__(self, *, uow: UnitOfWork, tenancy: TenancyRepository, storage: ObjectStorage) -> None:
        self._uow = uow
        self._tenancy = tenancy
        self._storage = storage

    async def list_contexts(
        self, *, user_id: UUID, role: Role, current_trainer_id: UUID | None
    ) -> list[ContextView]:
        async with self._uow.begin():
            if role is Role.COACH:
                coach_trainer = await self._tenancy.coach_trainer_id(user_id)
                trainer_ids = [coach_trainer] if coach_trainer else []
                profile_ids: dict[UUID, list[UUID]] = {}
            else:
                trainer_ids = await self._tenancy.player_trainer_ids(user_id)  # newest first
                profile_ids = await self._tenancy.linked_profile_ids_by_trainer(user_id)
            rows = await self._tenancy.trainer_rows(trainer_ids)
        return [
            ContextView(
                trainer_id=trainer_id,
                business_name=rows[trainer_id].business_name,
                slug=rows[trainer_id].slug,
                logo_url=self._logo_url(rows[trainer_id].logo_key),
                is_current=trainer_id == current_trainer_id,
                linked_player_profile_ids=profile_ids.get(trainer_id, []),
            )
            for trainer_id in trainer_ids
            if trainer_id in rows
        ]

    def _logo_url(self, logo_key: str | None) -> str | None:
        return self._storage.url_for(logo_key) if logo_key else None
```

Wiring (this task introduces the `ServiceBuilder` pattern in miniature; Task 12 completes it). In `src/api/deps.py` add:

```python
async def get_context_service(state: StateDep, session: SessionDep) -> ContextService:
    return ContextService(
        uow=UnitOfWork(session, state.job_queue_factory()),
        tenancy=TenancyRepository(session),
        storage=state.object_storage,
    )
```
Note: queue is irrelevant for a read; `state.job_queue_factory()` in tests returns the shared fake. Task 12 replaces this provider with the builder.

Schemas (`src/api/v1/me/schemas.py`):

```python
class ContextItem(BaseModel):
    trainer_id: UUID
    business_name: str
    slug: str
    logo_url: str | None
    is_current: bool
    linked_player_profile_ids: list[UUID]


class ContextsResponse(BaseModel):
    items: list[ContextItem]
```

Route in `src/api/v1/me/routes.py` (before `/password`):

```python
@router.get(
    "/contexts",
    response_model=ContextsResponse,
    summary="Trainer contexts the caller can switch to",
    operation_id="me_contexts",
    responses=error_responses(ErrorCode.UNAUTHENTICATED, ErrorCode.FORBIDDEN),
)
async def list_contexts(
    principal: Annotated[Principal, Depends(require_role(Role.PLAYER, Role.COACH))],
    service: Annotated[ContextService, Depends(get_context_service)],
) -> ContextsResponse:
    views = await service.list_contexts(
        user_id=principal.user_id, role=principal.role, current_trainer_id=principal.trainer_id
    )
    return ContextsResponse(items=[ContextItem(**asdict(view)) for view in views])
```
(imports: `asdict`, `Role`, `require_role`, `ContextService`, `get_context_service`, the two schemas.)

**Step 3:** Run `uv run pytest tests/e2e/test_me_contexts.py -q && uv run mypy src tests`. Expected: PASS.

**Step 4: Commit**

```bash
git add -A
git commit -m "feat(me): add GET /me/contexts (TASK-001 P2)"
```

---

### Task 11: Keyset pagination helper

**Files:**
- Create: `src/core/pagination.py`, `src/repositories/keyset.py`, `src/api/v1/common/pagination.py`, `tests/unit/test_pagination.py`

**Step 1: Write the failing test** `tests/unit/test_pagination.py`

```python
from datetime import UTC, datetime
from uuid import uuid4

from pytest import mark, raises

from src.core.errors import DomainError, ErrorCode
from src.core.pagination import Cursor, build_page, decode_cursor, encode_cursor

_AT = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)


def test__cursor__roundtrips() -> None:
    cursor = Cursor(_AT, uuid4())

    assert decode_cursor(encode_cursor(cursor)) == cursor


@mark.parametrize("raw", ["", "not-base64!!", "e30", "bm90LWpzb24"])
def test__cursor__garbage_is_a_validation_error(raw: str) -> None:
    with raises(DomainError) as raised:
        decode_cursor(raw)

    assert raised.value.code is ErrorCode.VALIDATION_ERROR


def test__build_page__extra_row_means_there_is_a_next_cursor() -> None:
    rows = [Cursor(_AT, uuid4()) for _ in range(3)]

    items, next_cursor = build_page(rows, 2, key=lambda row: row)

    assert items == rows[:2]
    assert next_cursor is not None and decode_cursor(next_cursor) == rows[1]


def test__build_page__exact_fit_has_no_next_cursor() -> None:
    rows = [Cursor(_AT, uuid4()) for _ in range(2)]

    assert build_page(rows, 2, key=lambda row: row) == (rows, None)
```

**Step 2:** Run. Expected: FAIL (ImportError).

**Step 3: Implement.**

`src/core/pagination.py`:

```python
from base64 import urlsafe_b64decode, urlsafe_b64encode
from binascii import Error as Base64Error
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from json import JSONDecodeError, dumps, loads
from uuid import UUID

from src.core.errors import DomainError, ErrorCode, ErrorDetailData

DEFAULT_LIMIT = 50
MAX_LIMIT = 200


@dataclass(frozen=True)
class Cursor:
    created_at: datetime
    id: UUID


@dataclass(frozen=True)
class PageRequest:
    limit: int
    after: Cursor | None

    @property
    def fetch_size(self) -> int:
        """Repositories fetch one extra row so `build_page` can tell whether there is a next page."""
        return self.limit + 1


def encode_cursor(cursor: Cursor) -> str:
    raw = dumps({"c": cursor.created_at.isoformat(), "i": str(cursor.id)}, separators=(",", ":"))
    return urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def decode_cursor(raw: str) -> Cursor:
    try:
        data = loads(urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
        return Cursor(datetime.fromisoformat(data["c"]), UUID(data["i"]))
    except (Base64Error, JSONDecodeError, KeyError, TypeError, ValueError) as exc:
        raise DomainError(
            ErrorCode.VALIDATION_ERROR,
            "Invalid cursor.",
            details=[ErrorDetailData("cursor", "Invalid cursor.", "invalid_cursor")],
        ) from exc


def build_page[T](
    rows: Sequence[T], limit: int, *, key: Callable[[T], Cursor]
) -> tuple[list[T], str | None]:
    items = list(rows[:limit])
    next_cursor = encode_cursor(key(items[-1])) if len(rows) > limit else None
    return items, next_cursor
```

`src/repositories/keyset.py`:

```python
from datetime import datetime
from uuid import UUID

from sqlalchemy import ColumnElement, true, tuple_
from sqlalchemy.orm import InstrumentedAttribute

from src.core.pagination import Cursor


def keyset_after(
    created_at: InstrumentedAttribute[datetime],
    row_id: InstrumentedAttribute[UUID],
    cursor: Cursor | None,
) -> ColumnElement[bool]:
    """Ascending keyset condition on (created_at, id)."""
    if cursor is None:
        return true()
    return tuple_(created_at, row_id) > tuple_(cursor.created_at, cursor.id)
```

`src/api/v1/common/pagination.py`:

```python
from typing import Annotated

from fastapi import Depends, Query

from src.core.pagination import DEFAULT_LIMIT, MAX_LIMIT, PageRequest, decode_cursor


async def page_request(
    cursor: Annotated[str | None, Query(max_length=200)] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
) -> PageRequest:
    return PageRequest(limit=limit, after=decode_cursor(cursor) if cursor else None)


PageDep = Annotated[PageRequest, Depends(page_request)]
```

**Step 4:** Run `uv run pytest tests/unit/test_pagination.py -q && uv run mypy src tests`. Expected: PASS.

**Step 5: Commit**

```bash
git add -A
git commit -m "feat(core): add keyset cursor pagination helpers (TASK-001 P2)"
```

---

### Task 12: `OneTimeTokenIssuer` extraction and `ServiceBuilder`

Registration, child login and email change all issue one-time tokens. `AuthService._issue_token` becomes a shared collaborator (DRY), then a builder wires new services.

**Files:**
- Create: `src/services/token_issuer.py`, `tests/integration/test_token_issuer.py`
- Modify: `src/services/auth.py`, `src/services/factory.py`, `src/api/state.py`, `src/api/deps.py`

**Step 1: Write the failing test** `tests/integration/test_token_issuer.py`

```python
from datetime import timedelta

from pytest import mark
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.config import Settings
from src.core.ports import JobName
from src.core.security import PasswordHasher, hash_token
from src.models.enums import OneTimeTokenPurpose
from src.repositories.one_time_tokens import OneTimeTokenRepository
from src.services.token_issuer import OneTimeTokenIssuer
from tests.fakes.clock import FrozenClock
from tests.fakes.queue import InMemoryJobQueue
from tests.helpers import create_user, delivery_ciphertext_of, read, reveal_token

pytestmark = mark.integration


async def test__token_issuer__stores_hash_payload_and_enqueues_by_row_id(
    db_session: AsyncSession, hasher: PasswordHasher, settings: Settings, clock: FrozenClock
) -> None:
    user = await create_user(db_session, hasher)
    queue = InMemoryJobQueue()
    issuer = OneTimeTokenIssuer(
        tokens=OneTimeTokenRepository(db_session),
        queue=queue,
        clock=clock,
        delivery_key=settings.delivery_encryption_key.get_secret_value(),
    )

    async with db_session.begin():
        ott_id = await issuer.issue(
            user.id,
            OneTimeTokenPurpose.EMAIL_CHANGE,
            timedelta(hours=24),
            JobName.SEND_EMAIL_CHANGE,
            payload={"new_email": "new@example.com"},
        )
    await queue.flush()

    row = await read(db_session, lambda s: OneTimeTokenRepository(s).get_by_id(ott_id))
    raw = await reveal_token(db_session, settings, queue, JobName.SEND_EMAIL_CHANGE)
    assert row is not None
    assert row.token_hash == hash_token(raw)
    assert row.payload == {"new_email": "new@example.com"}
    assert row.expires_at == clock.now() + timedelta(hours=24)
    assert queue.sent[0].job_id == f"send_email_change:{ott_id}"
    assert queue.sent[0].kwargs == {"ott_id": str(ott_id)}
    assert await delivery_ciphertext_of(db_session, ott_id) is not None


async def test__token_issuer__second_issue_supersedes_the_first(
    db_session: AsyncSession, hasher: PasswordHasher, settings: Settings, clock: FrozenClock
) -> None:
    user = await create_user(db_session, hasher)
    issuer = OneTimeTokenIssuer(
        tokens=OneTimeTokenRepository(db_session),
        queue=InMemoryJobQueue(),
        clock=clock,
        delivery_key=settings.delivery_encryption_key.get_secret_value(),
    )

    async with db_session.begin():
        first = await issuer.issue(
            user.id, OneTimeTokenPurpose.EMAIL_VERIFY, timedelta(hours=1), JobName.SEND_VERIFICATION_EMAIL
        )
        second = await issuer.issue(
            user.id, OneTimeTokenPurpose.EMAIL_VERIFY, timedelta(hours=1), JobName.SEND_VERIFICATION_EMAIL
        )

    old = await read(db_session, lambda s: OneTimeTokenRepository(s).get_by_id(first))
    assert old is not None and old.used_at is not None and old.delivery_ciphertext is None
    assert first != second
```

**Step 2:** Run. Expected: FAIL (ImportError).

**Step 3: Implement.**

`src/services/token_issuer.py` (the body is the current `AuthService._issue_token`):

```python
from collections.abc import Mapping
from datetime import timedelta
from uuid import UUID, uuid7

from src.core.ports import Clock, JobName, JobQueue
from src.core.security import encrypt_delivery, generate_opaque_token, hash_token
from src.models.enums import OneTimeTokenPurpose
from src.models.identity import OneTimeToken
from src.repositories.one_time_tokens import OneTimeTokenRepository


class OneTimeTokenIssuer:
    """Issues a one-time token and queues its email. Never opens a transaction."""

    def __init__(
        self, *, tokens: OneTimeTokenRepository, queue: JobQueue, clock: Clock, delivery_key: str
    ) -> None:
        self._tokens = tokens
        self._queue = queue
        self._clock = clock
        self._delivery_key = delivery_key

    async def issue(
        self,
        user_id: UUID,
        purpose: OneTimeTokenPurpose,
        ttl: timedelta,
        job: JobName,
        *,
        payload: Mapping[str, str] | None = None,
    ) -> UUID:
        now = self._clock.now()
        raw_token = generate_opaque_token()
        ott_id = uuid7()
        await self._tokens.supersede_open(user_id, purpose, now)
        self._tokens.add(
            OneTimeToken(
                id=ott_id,
                user_id=user_id,
                purpose=purpose,
                token_hash=hash_token(raw_token),
                payload=dict(payload) if payload else None,
                delivery_ciphertext=encrypt_delivery(self._delivery_key, raw_token, row_id=ott_id),
                expires_at=now + ttl,
            )
        )
        # Decision A2: the job gets the row id only; the encrypted token stays on the row.
        self._queue.enqueue_after_commit(job, job_id=f"{job.value}:{ott_id}", ott_id=str(ott_id))
        return ott_id
```

`src/services/auth.py`: add constructor argument `issuer: OneTimeTokenIssuer` (stored as `self._issuer`); replace the body of `_issue_token` callers: delete `_issue_token`, and in `request_password_reset` / `resend_verification` call

```python
await self._issuer.issue(
    user.id,
    OneTimeTokenPurpose.PASSWORD_RESET,
    timedelta(minutes=self._settings.password_reset_ttl_minutes),
    JobName.SEND_PASSWORD_RESET,
)
```
and the verification equivalent with `timedelta(hours=self._settings.email_verify_ttl_hours)`. Remove now-unused imports (`encrypt_delivery`, `generate_opaque_token`, `OneTimeToken`, `uuid7`) and the `queue`/`one_time_tokens` constructor arguments only if no other method uses them (`self._otts` is still used by `consume`/`find_open`; `self._queue` becomes unused, remove it). Update `build_auth_service` accordingly and construct the issuer there.

`src/services/factory.py`: add the builder (new services are added to it by later tasks):

```python
@dataclass(frozen=True)
class ServiceDeps:
    clock: Clock
    settings: Settings
    hasher: PasswordHasher
    codec: AccessTokenCodec
    redis: Redis
    storage: ObjectStorage
    rsvp: RsvpGateway


class ServiceBuilder:
    """One construction point per request for every service added after P1."""

    def __init__(self, *, session: AsyncSession, queue: JobQueue, deps: ServiceDeps) -> None:
        self._session = session
        self._queue = queue
        self._deps = deps

    def contexts(self) -> ContextService:
        return ContextService(
            uow=self._uow(),
            tenancy=TenancyRepository(self._session),
            storage=self._deps.storage,
        )

    def _uow(self) -> UnitOfWork:
        return UnitOfWork(self._session, self._queue)

    def _issuer(self) -> OneTimeTokenIssuer:
        return OneTimeTokenIssuer(
            tokens=OneTimeTokenRepository(self._session),
            queue=self._queue,
            clock=self._deps.clock,
            delivery_key=self._deps.settings.delivery_encryption_key.get_secret_value(),
        )

    def _cache(self) -> PrincipalCache:
        return PrincipalCache(
            self._deps.redis, ttl_seconds=self._deps.settings.principal_cache_ttl_seconds
        )

    def _audit(self) -> AuditService:
        return AuditService(AuditRepository(self._session), self._deps.clock)
```

`src/api/state.py`: add the `service_deps()` method from Task 9 (now `ServiceDeps` exists).

`src/api/providers.py` (new):

```python
from typing import Annotated

from fastapi import Depends

from src.api.deps import SessionDep, StateDep, get_job_queue
from src.core.ports import JobQueue
from src.services.contexts import ContextService
from src.services.factory import ServiceBuilder


async def get_service_builder(
    state: StateDep, session: SessionDep, queue: Annotated[JobQueue, Depends(get_job_queue)]
) -> ServiceBuilder:
    return ServiceBuilder(session=session, queue=queue, deps=state.service_deps())


BuilderDep = Annotated[ServiceBuilder, Depends(get_service_builder)]


async def get_context_service(builder: BuilderDep) -> ContextService:
    return builder.contexts()
```

Remove `get_context_service` from `src/api/deps.py` (Task 10) and import it from `src.api.providers` in `src/api/v1/me/routes.py`. Later tasks add one provider per service here.

**Step 4:** Run `uv run ruff format . && uv run pytest -q && uv run mypy src tests`. Expected: PASS, including every P1 test that issues reset/verification tokens (regression net for the extraction).

**Step 5: Commit**

```bash
git add -A
git commit -m "refactor(services): extract OneTimeTokenIssuer and add ServiceBuilder (TASK-001 P2)"
```

---

# Phase D: Dependents and child login

### Task 13: `PlayerRepository` and `PlayerService` (dependents CRUD)

**Files:**
- Create: `src/repositories/players.py`, `src/services/players.py`, `tests/unit/test_age.py`, `tests/integration/test_player_service.py`
- Modify: `src/services/factory.py` (`ServiceBuilder.players`), `tests/conftest.py` (shared `service_deps` and `builder` fixtures)

**Step 1: Write the failing tests**

`tests/conftest.py` additions (imports: `from fakeredis import FakeAsyncRedis`, `ServiceBuilder`, `ServiceDeps` from `src.services.factory`, `AccessTokenCodec`, `InMemoryJobQueue`, `InMemoryObjectStorage`, `FakeRsvpGateway`, `AsyncSession`):

```python
@fixture
def service_deps(
    settings: Settings,
    clock: FrozenClock,
    hasher: PasswordHasher,
    codec: AccessTokenCodec,
    redis: FakeAsyncRedis,
    object_storage: InMemoryObjectStorage,
    rsvp: FakeRsvpGateway,
) -> ServiceDeps:
    return ServiceDeps(
        clock=clock, settings=settings, hasher=hasher, codec=codec,
        redis=redis, storage=object_storage, rsvp=rsvp,
    )


@fixture
def builder(
    db_session: AsyncSession, job_queue: InMemoryJobQueue, service_deps: ServiceDeps
) -> ServiceBuilder:
    return ServiceBuilder(session=db_session, queue=job_queue, deps=service_deps)
```

`tests/unit/test_age.py`:

```python
from datetime import date

from pytest import mark

from src.services.players import age_in_years

_TODAY = date(2026, 12, 14)


@mark.parametrize(
    ("birth_date", "expected"),
    [
        (date(2025, 12, 14), 1),  # first birthday today
        (date(2025, 12, 15), 0),  # one day short
        (date(2008, 12, 14), 18),
        (date(2007, 12, 14), 19),
        (date(2008, 12, 15), 17),
        (date(2028, 2, 29), -2),  # future
        (date(2024, 2, 29), 2),  # leap-day birthday, past it this year
    ],
)
def test__age_in_years__counts_completed_years(birth_date: date, expected: int) -> None:
    assert age_in_years(birth_date, _TODAY) == expected
```

`tests/integration/test_player_service.py`:

```python
from datetime import date, timedelta
from uuid import uuid4

from pytest import fixture, mark, raises
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.errors import DomainError, ErrorCode
from src.core.pagination import PageRequest
from src.core.security import PasswordHasher
from src.models.enums import Gender, LinkStatus
from src.models.identity import User
from src.services.factory import ServiceBuilder
from src.services.players import NewDependent
from tests.fakes.clock import FrozenClock
from tests.fakes.rsvp import FakeRsvpGateway
from tests.helpers import (
    create_player_profile,
    create_trainer,
    create_user,
    link_player,
)

pytestmark = mark.integration


@fixture
async def parent(db_session: AsyncSession, hasher: PasswordHasher) -> User:
    return await create_user(db_session, hasher, email="parent@example.com")


@fixture
async def trainer(db_session: AsyncSession, hasher: PasswordHasher) -> User:
    return await create_trainer(db_session, hasher)


@fixture
async def linked_parent(
    db_session: AsyncSession, parent: User, trainer: User, clock: FrozenClock
) -> User:
    own = await create_player_profile(db_session, parent)
    await link_player(db_session, trainer, own, linked_at=clock.now())
    return parent


def _new(clock: FrozenClock, **overrides: object) -> NewDependent:
    base = {
        "display_name": "Mia Doe",
        "birth_date": clock.now().date() - timedelta(days=365 * 10 + 3),
        "gender": Gender.FEMALE,
        "school": None,
        "jersey_number": None,
        "emergency_contact": None,
        "trainer_ids": [],
        "token_spend_requires_approval": True,
    }
    return NewDependent(**{**base, **overrides})  # type: ignore[arg-type]


async def test__players__create_links_dependent_to_the_callers_trainers(
    builder: ServiceBuilder, linked_parent: User, trainer: User, clock: FrozenClock
) -> None:
    view = await builder.players().create(
        linked_parent.id, _new(clock, trainer_ids=[trainer.id]), allow_duplicate=False
    )

    assert view.profile.is_dependent and view.profile.owner_user_id == linked_parent.id
    assert [(link.trainer_id, link.business_name, link.status) for link in view.links] == [
        (trainer.id, "Acme Tennis", LinkStatus.ACTIVE)
    ]


@mark.parametrize("age_days", [0, 365 * 19 + 10, -30])
async def test__players__age_outside_1_to_18_is_invalid_age(
    builder: ServiceBuilder, linked_parent: User, clock: FrozenClock, age_days: int
) -> None:
    born = clock.now().date() - timedelta(days=age_days)

    with raises(DomainError) as raised:
        await builder.players().create(linked_parent.id, _new(clock, birth_date=born), allow_duplicate=False)

    assert raised.value.code is ErrorCode.INVALID_AGE


async def test__players__trainer_not_linked_to_caller_is_not_found(
    builder: ServiceBuilder, linked_parent: User, clock: FrozenClock
) -> None:
    with raises(DomainError) as raised:
        await builder.players().create(
            linked_parent.id, _new(clock, trainer_ids=[uuid4()]), allow_duplicate=False
        )

    assert raised.value.code is ErrorCode.NOT_FOUND


async def test__players__duplicate_name_and_birth_date_needs_allow_duplicate(
    builder: ServiceBuilder, linked_parent: User, clock: FrozenClock
) -> None:
    service = builder.players()
    await service.create(linked_parent.id, _new(clock), allow_duplicate=False)

    with raises(DomainError) as raised:
        await service.create(linked_parent.id, _new(clock, display_name="mia DOE"), allow_duplicate=False)
    second = await service.create(linked_parent.id, _new(clock), allow_duplicate=True)

    assert raised.value.code is ErrorCode.DUPLICATE_PLAYER
    assert second.profile.id is not None


async def test__players__child_login_cannot_create_dependents(
    db_session: AsyncSession, builder: ServiceBuilder, parent: User, hasher: PasswordHasher, clock: FrozenClock
) -> None:
    child = await create_user(db_session, hasher, email="child@example.com", username="kid")
    await create_player_profile(db_session, parent, is_dependent=True, login_user=child)

    with raises(DomainError) as raised:
        await builder.players().create(child.id, _new(clock), allow_duplicate=False)

    assert raised.value.code is ErrorCode.CHILD_FORBIDDEN


async def test__players__foreign_profile_is_not_found(
    db_session: AsyncSession, builder: ServiceBuilder, linked_parent: User, hasher: PasswordHasher, clock: FrozenClock
) -> None:
    other = await create_user(db_session, hasher, email="other@example.com")
    view = await builder.players().create(other.id, _new(clock), allow_duplicate=False)

    with raises(DomainError) as raised:
        await builder.players().get(linked_parent.id, view.profile.id)

    assert raised.value.code is ErrorCode.NOT_FOUND


async def test__players__update_changes_fields_and_revalidates_age(
    builder: ServiceBuilder, linked_parent: User, clock: FrozenClock
) -> None:
    service = builder.players()
    created = await service.create(linked_parent.id, _new(clock), allow_duplicate=False)

    updated = await service.update(
        linked_parent.id, created.profile.id, {"token_spend_requires_approval": False, "jersey_number": 7}
    )
    with raises(DomainError) as raised:
        await service.update(linked_parent.id, created.profile.id, {"birth_date": date(1990, 1, 1)})

    assert (updated.profile.token_spend_requires_approval, updated.profile.jersey_number) == (False, 7)
    assert raised.value.code is ErrorCode.INVALID_AGE


async def test__players__list_is_keyset_paginated(
    builder: ServiceBuilder, linked_parent: User, clock: FrozenClock
) -> None:
    service = builder.players()
    for name in ("A One", "B Two", "C Three"):
        await service.create(linked_parent.id, _new(clock, display_name=name), allow_duplicate=False)

    first, cursor = await service.list_dependents(linked_parent.id, PageRequest(limit=2, after=None))

    assert [view.profile.display_name for view in first] == ["A One", "B Two"] and cursor is not None


async def test__players__delete_is_blocked_by_commitments_then_soft_deletes(
    builder: ServiceBuilder, linked_parent: User, trainer: User, rsvp: FakeRsvpGateway, clock: FrozenClock
) -> None:
    service = builder.players()
    created = await service.create(
        linked_parent.id, _new(clock, trainer_ids=[trainer.id]), allow_duplicate=False
    )
    rsvp.blocked.add((created.profile.id, trainer.id))

    with raises(DomainError) as blocked:
        await service.delete(linked_parent.id, created.profile.id)
    rsvp.blocked.clear()
    await service.delete(linked_parent.id, created.profile.id)
    with raises(DomainError) as gone:
        await service.get(linked_parent.id, created.profile.id)

    assert blocked.value.code is ErrorCode.ACTIVE_COMMITMENTS
    assert gone.value.code is ErrorCode.NOT_FOUND
```

Replace the `_new` helper's `**overrides: object` / `type: ignore` with a typed keyword-only signature before running (`display_name: str = "Mia Doe"`, `birth_date: date | None = None`, `trainer_ids: Sequence[UUID] = ()`, build `NewDependent` directly). `uv run ruff format tests` afterwards.

**Step 2:** Run both files. Expected: FAIL (ImportError).

**Step 3: Implement**

`src/repositories/players.py`:

```python
from dataclasses import dataclass
from datetime import date, datetime
from collections.abc import Sequence
from uuid import UUID

from sqlalchemy import exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.pagination import PageRequest
from src.models.enums import LinkStatus
from src.models.profiles import PlayerProfile, TrainerPlayerLink, TrainerProfile
from src.repositories.keyset import keyset_after
from src.repositories.tenancy import own_profile_clause


@dataclass(frozen=True)
class LinkRow:
    player_profile_id: UUID
    trainer_id: UUID
    business_name: str
    status: LinkStatus
    linked_at: datetime


class PlayerRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    def add(self, profile: PlayerProfile) -> None:
        self._session.add(profile)

    def add_link(self, link: TrainerPlayerLink) -> None:
        self._session.add(link)

    async def own_profile(self, user_id: UUID) -> PlayerProfile | None:
        result = await self._session.execute(
            select(PlayerProfile)
            .where(own_profile_clause(user_id), PlayerProfile.is_active.is_(True))
            .limit(1)
        )
        return result.scalar_one_or_none()

    async def is_child_login(self, user_id: UUID) -> bool:
        result = await self._session.execute(
            select(exists().where(PlayerProfile.login_user_id == user_id))
        )
        return bool(result.scalar_one())

    async def get_owned_dependent(
        self, owner_id: UUID, player_id: UUID, *, for_update: bool = False
    ) -> PlayerProfile | None:
        statement = select(PlayerProfile).where(
            PlayerProfile.id == player_id,
            PlayerProfile.owner_user_id == owner_id,
            PlayerProfile.is_dependent.is_(True),
            PlayerProfile.is_active.is_(True),
        )
        if for_update:
            statement = statement.with_for_update().execution_options(populate_existing=True)
        return (await self._session.execute(statement)).scalar_one_or_none()

    async def get_linked_player(self, trainer_id: UUID, player_id: UUID) -> PlayerProfile | None:
        """Trainer view (FR-052): the profile must have an ACTIVE link to this trainer."""
        result = await self._session.execute(
            select(PlayerProfile)
            .join(TrainerPlayerLink, TrainerPlayerLink.player_profile_id == PlayerProfile.id)
            .where(
                PlayerProfile.id == player_id,
                PlayerProfile.is_active.is_(True),
                TrainerPlayerLink.trainer_id == trainer_id,
                TrainerPlayerLink.status == LinkStatus.ACTIVE,
            )
        )
        return result.scalar_one_or_none()

    async def has_duplicate(self, owner_id: UUID, display_name: str, birth_date: date) -> bool:
        result = await self._session.execute(
            select(
                exists().where(
                    PlayerProfile.owner_user_id == owner_id,
                    PlayerProfile.is_active.is_(True),
                    PlayerProfile.is_dependent.is_(True),
                    PlayerProfile.birth_date == birth_date,
                    func.lower(PlayerProfile.display_name) == display_name.lower(),
                )
            )
        )
        return bool(result.scalar_one())

    async def list_owned_dependents(self, owner_id: UUID, page: PageRequest) -> list[PlayerProfile]:
        result = await self._session.execute(
            select(PlayerProfile)
            .where(
                PlayerProfile.owner_user_id == owner_id,
                PlayerProfile.is_dependent.is_(True),
                PlayerProfile.is_active.is_(True),
                keyset_after(PlayerProfile.created_at, PlayerProfile.id, page.after),
            )
            .order_by(PlayerProfile.created_at, PlayerProfile.id)
            .limit(page.fetch_size)
        )
        return list(result.scalars())

    async def links_for(self, profile_ids: Sequence[UUID]) -> dict[UUID, list[LinkRow]]:
        result = await self._session.execute(
            select(TrainerPlayerLink, TrainerProfile.business_name)
            .join(TrainerProfile, TrainerProfile.user_id == TrainerPlayerLink.trainer_id)
            .where(TrainerPlayerLink.player_profile_id.in_(profile_ids))
            .order_by(TrainerPlayerLink.linked_at, TrainerPlayerLink.id)
        )
        grouped: dict[UUID, list[LinkRow]] = {}
        for link, business_name in result.all():
            grouped.setdefault(link.player_profile_id, []).append(
                LinkRow(link.player_profile_id, link.trainer_id, business_name, link.status, link.linked_at)
            )
        return grouped

    async def get_link(
        self, trainer_id: UUID, player_id: UUID, *, for_update: bool = False
    ) -> TrainerPlayerLink | None:
        statement = select(TrainerPlayerLink).where(
            TrainerPlayerLink.trainer_id == trainer_id,
            TrainerPlayerLink.player_profile_id == player_id,
        )
        if for_update:
            statement = statement.with_for_update().execution_options(populate_existing=True)
        return (await self._session.execute(statement)).scalar_one_or_none()

    async def active_links(self, player_id: UUID) -> list[TrainerPlayerLink]:
        result = await self._session.execute(
            select(TrainerPlayerLink)
            .where(
                TrainerPlayerLink.player_profile_id == player_id,
                TrainerPlayerLink.status == LinkStatus.ACTIVE,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        return list(result.scalars())
```

`src/services/players.py` (this task: create/list/get/update/delete; links come in Task 15):

```python
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from uuid import UUID, uuid7

from src.core.errors import DomainError, ErrorCode
from src.core.pagination import Cursor, PageRequest, build_page
from src.core.ports import Clock, RsvpGateway
from src.db.session import UnitOfWork
from src.models.enums import Gender, LinkSource, LinkStatus
from src.models.profiles import PlayerProfile, TrainerPlayerLink
from src.repositories.players import LinkRow, PlayerRepository
from src.repositories.tenancy import TenancyRepository
from src.services.principal_cache import PrincipalCache

MIN_AGE = 1
MAX_AGE = 18
_EDITABLE = frozenset(
    {
        "display_name", "birth_date", "gender", "school", "jersey_number",
        "emergency_contact", "token_spend_requires_approval",
    }
)

type FieldValue = str | int | bool | date | Gender | dict[str, str | None] | None


@dataclass(frozen=True)
class NewDependent:
    display_name: str
    birth_date: date
    gender: Gender
    school: str | None
    jersey_number: int | None
    emergency_contact: dict[str, str | None] | None
    trainer_ids: Sequence[UUID]
    token_spend_requires_approval: bool


@dataclass(frozen=True)
class PlayerView:
    profile: PlayerProfile
    links: list[LinkRow]


def age_in_years(birth_date: date, today: date) -> int:
    years = today.year - birth_date.year
    if (today.month, today.day) < (birth_date.month, birth_date.day):
        years -= 1
    return years


class PlayerService:
    def __init__(
        self,
        *,
        uow: UnitOfWork,
        players: PlayerRepository,
        tenancy: TenancyRepository,
        rsvp: RsvpGateway,
        principal_cache: PrincipalCache,
        clock: Clock,
    ) -> None:
        self._uow = uow
        self._players = players
        self._tenancy = tenancy
        self._rsvp = rsvp
        self._cache = principal_cache
        self._clock = clock

    async def create(
        self, owner_id: UUID, data: NewDependent, *, allow_duplicate: bool
    ) -> PlayerView:
        async with self._uow.begin():
            await self.forbid_child(owner_id)
            self._check_age(data.birth_date)
            linked = set(await self._tenancy.player_trainer_ids(owner_id))
            if not set(data.trainer_ids) <= linked:
                raise _not_found()
            duplicate = await self._players.has_duplicate(
                owner_id, data.display_name, data.birth_date
            )
            if duplicate and not allow_duplicate:
                raise DomainError(ErrorCode.DUPLICATE_PLAYER, "A dependent with this name exists.")
            profile = PlayerProfile(
                id=uuid7(),
                owner_user_id=owner_id,
                display_name=data.display_name,
                birth_date=data.birth_date,
                gender=data.gender,
                school=data.school,
                jersey_number=data.jersey_number,
                is_dependent=True,
                emergency_contact=data.emergency_contact,
                token_spend_requires_approval=data.token_spend_requires_approval,
            )
            self._players.add(profile)
            now = self._clock.now()
            for trainer_id in dict.fromkeys(data.trainer_ids):
                self._players.add_link(_new_link(trainer_id, profile.id, now))
            return await self._view(profile)

    async def list_dependents(
        self, owner_id: UUID, page: PageRequest
    ) -> tuple[list[PlayerView], str | None]:
        async with self._uow.begin():
            rows = await self._players.list_owned_dependents(owner_id, page)
            profiles, next_cursor = build_page(
                rows, page.limit, key=lambda row: Cursor(row.created_at, row.id)
            )
            links = await self._players.links_for([profile.id for profile in profiles])
            return [PlayerView(profile, links.get(profile.id, [])) for profile in profiles], next_cursor

    async def get(self, owner_id: UUID, player_id: UUID) -> PlayerView:
        async with self._uow.begin():
            return await self._view(await self._owned(owner_id, player_id))

    async def update(
        self, owner_id: UUID, player_id: UUID, changes: Mapping[str, FieldValue]
    ) -> PlayerView:
        """`changes` is `model_dump(exclude_unset=True)` of the request."""
        async with self._uow.begin():
            profile = await self._owned(owner_id, player_id)
            birth_date = changes.get("birth_date")
            if isinstance(birth_date, date):
                self._check_age(birth_date)
            for name, new_value in changes.items():
                if name in _EDITABLE:
                    setattr(profile, name, new_value)
            return await self._view(profile)

    async def delete(self, owner_id: UUID, player_id: UUID) -> None:
        async with self._uow.begin():
            await self.forbid_child(owner_id)
            profile = await self._owned(owner_id, player_id, for_update=True)
            links = await self._players.active_links(profile.id)
            for link in links:
                await self._ensure_no_commitments(profile.id, link.trainer_id)
            for link in links:
                link.status = LinkStatus.INACTIVE
            profile.is_active = False
        if profile.login_user_id is not None:
            await self._cache.invalidate(profile.login_user_id)

    async def forbid_child(self, user_id: UUID) -> None:
        if await self._players.is_child_login(user_id):
            raise DomainError(ErrorCode.CHILD_FORBIDDEN, "Child accounts cannot do this.")

    async def _owned(
        self, owner_id: UUID, player_id: UUID, *, for_update: bool = False
    ) -> PlayerProfile:
        profile = await self._players.get_owned_dependent(owner_id, player_id, for_update=for_update)
        if profile is None:
            raise _not_found()
        return profile

    async def _view(self, profile: PlayerProfile) -> PlayerView:
        links = await self._players.links_for([profile.id])
        return PlayerView(profile, links.get(profile.id, []))

    async def _ensure_no_commitments(self, player_id: UUID, trainer_id: UUID) -> None:
        blocked = await self._rsvp.has_future_paid_commitments(
            player_profile_id=player_id, trainer_id=trainer_id
        )
        if blocked:
            raise DomainError(ErrorCode.ACTIVE_COMMITMENTS, "A paid booking blocks this change.")

    def _check_age(self, birth_date: date) -> None:
        if not MIN_AGE <= age_in_years(birth_date, self._clock.now().date()) <= MAX_AGE:
            raise DomainError(ErrorCode.INVALID_AGE, "Dependents must be 1 to 18 years old.")


def _new_link(trainer_id: UUID, player_id: UUID, now: datetime) -> TrainerPlayerLink:
    return TrainerPlayerLink(
        id=uuid7(),
        trainer_id=trainer_id,
        player_profile_id=player_id,
        source=LinkSource.PARENT,
        linked_at=now,
        status=LinkStatus.ACTIVE,
    )


def _not_found() -> DomainError:
    return DomainError(ErrorCode.NOT_FOUND, "Not found.")
```
(import `datetime` too.) Note `forbid_child` is public because Tasks 15/16 reuse it. `delete` uses `profile` after the `with` block; `expire_on_commit=False` keeps it readable.

`ServiceBuilder.players()` as designed (import `PlayerRepository`, `PlayerService`).

**Step 4:** Run `uv run ruff format . && uv run pytest tests/unit/test_age.py tests/integration/test_player_service.py -q && uv run mypy src tests`. Expected: PASS.

**Step 5: Commit**

```bash
git add -A
git commit -m "feat(players): add dependent profiles service with age, duplicate and commitment rules (TASK-001 P2)"
```

---

### Task 14: `/me/players` CRUD routes

**Files:**
- Create: `src/api/v1/me/players.py`, `src/api/v1/me/player_schemas.py`, `tests/e2e/test_me_players.py`
- Modify: `src/api/providers.py`, `src/api/v1/router.py`

**Step 1: Write the failing tests** `tests/e2e/test_me_players.py`

```python
from http import HTTPStatus

from httpx import AsyncClient
from pytest import fixture, mark
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.security import PasswordHasher
from src.models.identity import User
from tests.e2e.conftest import bearer, login
from tests.fakes.clock import FrozenClock
from tests.helpers import (
    create_player_profile,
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
    client: AsyncClient, headers: dict[str, str], db_session: AsyncSession
) -> None:
    trainer_id = (await client.get("/api/v1/me/contexts", headers=headers)).json()["items"][0]["trainer_id"]

    created = await client.post(_PLAYERS, json=_BODY | {"trainer_ids": [trainer_id]}, headers=headers)
    fetched = await client.get(f"{_PLAYERS}/{created.json()['id']}", headers=headers)

    body = created.json()
    assert created.status_code == HTTPStatus.CREATED
    assert fetched.json() == body
    assert {key: body[key] for key in ("display_name", "birth_date", "gender", "is_dependent", "has_login", "token_spend_requires_approval")} == {
        "display_name": "Mia Doe", "birth_date": "2016-06-01", "gender": "female",
        "is_dependent": True, "has_login": False, "token_spend_requires_approval": True,
    }
    assert [(link["trainer_id"], link["business_name"], link["status"]) for link in body["links"]] == [
        (trainer_id, "Acme Tennis", "active")
    ]


async def test__me_players__validation_and_conflict_errors(
    client: AsyncClient, headers: dict[str, str]
) -> None:
    too_old = await client.post(_PLAYERS, json=_BODY | {"birth_date": "1990-01-01"}, headers=headers)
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


async def test__me_players__patch_delete_and_pagination(
    client: AsyncClient, headers: dict[str, str]
) -> None:
    ids = []
    for name in ("A One", "B Two", "C Three"):
        ids.append((await client.post(_PLAYERS, json=_BODY | {"display_name": name}, headers=headers)).json()["id"])

    patched = await client.patch(
        f"{_PLAYERS}/{ids[0]}", json={"token_spend_requires_approval": False}, headers=headers
    )
    null_required = await client.patch(f"{_PLAYERS}/{ids[0]}", json={"gender": None}, headers=headers)
    page = await client.get(f"{_PLAYERS}?limit=2", headers=headers)
    rest = await client.get(f"{_PLAYERS}?limit=2&cursor={page.json()['next_cursor']}", headers=headers)
    deleted = await client.delete(f"{_PLAYERS}/{ids[0]}", headers=headers)
    after = await client.get(f"{_PLAYERS}/{ids[0]}", headers=headers)

    assert patched.json()["token_spend_requires_approval"] is False
    assert null_required.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert [item["id"] for item in page.json()["items"]] == ids[:2]
    assert [item["id"] for item in rest.json()["items"]] == ids[2:] and rest.json()["next_cursor"] is None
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
```

Unused imports (`User`) get flagged by ruff; remove them when formatting. Tests with a fixed `birth_date` rely on `FrozenClock` at 2026-12-14: 2016-06-01 is age 10.

**Step 2:** Run. Expected: FAIL (404).

**Step 3: Implement**

`src/api/v1/me/player_schemas.py`:

```python
from datetime import date, datetime
from typing import Self
from uuid import UUID

from pydantic import BaseModel, Field, model_validator

from src.api.v1.common.schemas import StrictRequest
from src.models.enums import Gender, LinkStatus
from src.repositories.players import LinkRow
from src.services.players import PlayerView

_NOT_NULLABLE = ("display_name", "birth_date", "gender", "token_spend_requires_approval")


class EmergencyContact(BaseModel):
    name: str = Field(max_length=120)
    phone: str = Field(max_length=32)
    relationship: str | None = Field(default=None, max_length=60)


class CreateDependent(StrictRequest):
    display_name: str = Field(min_length=1, max_length=100)
    birth_date: date
    gender: Gender
    school: str | None = Field(default=None, max_length=255)
    jersey_number: int | None = Field(default=None, ge=0, le=99)
    emergency_contact: EmergencyContact | None = None
    trainer_ids: list[UUID] = Field(default_factory=list, max_length=20)
    token_spend_requires_approval: bool = True


class UpdateDependent(StrictRequest):
    display_name: str | None = Field(default=None, min_length=1, max_length=100)
    birth_date: date | None = None
    gender: Gender | None = None
    school: str | None = Field(default=None, max_length=255)
    jersey_number: int | None = Field(default=None, ge=0, le=99)
    emergency_contact: EmergencyContact | None = None
    token_spend_requires_approval: bool | None = None

    @model_validator(mode="after")
    def _required_fields_cannot_be_null(self) -> Self:
        for name in _NOT_NULLABLE:
            if name in self.model_fields_set and getattr(self, name) is None:
                raise ValueError(f"{name} cannot be null")
        return self


class TrainerLinkOut(BaseModel):
    trainer_id: UUID
    business_name: str
    status: LinkStatus
    linked_at: datetime


class PlayerProfileResponse(BaseModel):
    id: UUID
    display_name: str
    birth_date: date | None
    gender: Gender | None
    school: str | None
    jersey_number: int | None
    skill_level: str | None
    is_dependent: bool
    has_login: bool
    token_spend_requires_approval: bool
    emergency_contact: EmergencyContact | None
    links: list[TrainerLinkOut]


def to_link_out(link: LinkRow) -> TrainerLinkOut:
    return TrainerLinkOut(
        trainer_id=link.trainer_id,
        business_name=link.business_name,
        status=link.status,
        linked_at=link.linked_at,
    )


def to_player_response(view: PlayerView) -> PlayerProfileResponse:
    profile = view.profile
    return PlayerProfileResponse(
        id=profile.id,
        display_name=profile.display_name,
        birth_date=profile.birth_date,
        gender=profile.gender,
        school=profile.school,
        jersey_number=profile.jersey_number,
        skill_level=profile.skill_level,
        is_dependent=profile.is_dependent,
        has_login=profile.login_user_id is not None,
        token_spend_requires_approval=profile.token_spend_requires_approval,
        emergency_contact=(
            EmergencyContact(**profile.emergency_contact) if profile.emergency_contact else None
        ),
        links=[to_link_out(link) for link in view.links],
    )
```

`src/api/v1/me/players.py`:

```python
from http import HTTPStatus
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Response

from src.api.deps import Principal, require_role
from src.api.providers import get_player_service
from src.api.v1.common.pagination import PageDep
from src.api.v1.common.responses import error_responses
from src.api.v1.common.schemas import CursorPage
from src.api.v1.me.player_schemas import (
    CreateDependent,
    PlayerProfileResponse,
    UpdateDependent,
    to_player_response,
)
from src.core.errors import ErrorCode
from src.models.enums import Role
from src.services.players import NewDependent, PlayerService

router = APIRouter(prefix="/me/players", tags=["players"])

_PlayerDep = Annotated[Principal, Depends(require_role(Role.PLAYER))]
_ServiceDep = Annotated[PlayerService, Depends(get_player_service)]


@router.get(
    "",
    response_model=CursorPage[PlayerProfileResponse],
    summary="List my dependents",
    operation_id="players_list",
    responses=error_responses(ErrorCode.UNAUTHENTICATED, ErrorCode.FORBIDDEN),
)
async def list_players(
    principal: _PlayerDep, service: _ServiceDep, page: PageDep
) -> CursorPage[PlayerProfileResponse]:
    views, next_cursor = await service.list_dependents(principal.user_id, page)
    return CursorPage(items=[to_player_response(view) for view in views], next_cursor=next_cursor)


@router.post(
    "",
    status_code=HTTPStatus.CREATED,
    response_model=PlayerProfileResponse,
    summary="Create a dependent",
    operation_id="players_create",
    responses=error_responses(
        ErrorCode.CHILD_FORBIDDEN,
        ErrorCode.NOT_FOUND,
        ErrorCode.DUPLICATE_PLAYER,
        ErrorCode.INVALID_AGE,
    ),
)
async def create_player(
    body: CreateDependent,
    principal: _PlayerDep,
    service: _ServiceDep,
    allow_duplicate: bool = False,
) -> PlayerProfileResponse:
    data = NewDependent(
        display_name=body.display_name,
        birth_date=body.birth_date,
        gender=body.gender,
        school=body.school,
        jersey_number=body.jersey_number,
        emergency_contact=body.emergency_contact.model_dump() if body.emergency_contact else None,
        trainer_ids=body.trainer_ids,
        token_spend_requires_approval=body.token_spend_requires_approval,
    )
    view = await service.create(principal.user_id, data, allow_duplicate=allow_duplicate)
    return to_player_response(view)


@router.get(
    "/{player_id}",
    response_model=PlayerProfileResponse,
    summary="Get a dependent",
    operation_id="players_get",
    responses=error_responses(ErrorCode.NOT_FOUND),
)
async def get_player(
    player_id: UUID, principal: _PlayerDep, service: _ServiceDep
) -> PlayerProfileResponse:
    return to_player_response(await service.get(principal.user_id, player_id))


@router.patch(
    "/{player_id}",
    response_model=PlayerProfileResponse,
    summary="Update a dependent",
    operation_id="players_update",
    responses=error_responses(ErrorCode.NOT_FOUND, ErrorCode.INVALID_AGE),
)
async def update_player(
    player_id: UUID, body: UpdateDependent, principal: _PlayerDep, service: _ServiceDep
) -> PlayerProfileResponse:
    changes = body.model_dump(exclude_unset=True)
    return to_player_response(await service.update(principal.user_id, player_id, changes))


@router.delete(
    "/{player_id}",
    status_code=HTTPStatus.NO_CONTENT,
    response_class=Response,
    summary="Remove a dependent (soft)",
    operation_id="players_delete",
    responses=error_responses(
        ErrorCode.CHILD_FORBIDDEN, ErrorCode.NOT_FOUND, ErrorCode.ACTIVE_COMMITMENTS
    ),
)
async def delete_player(player_id: UUID, principal: _PlayerDep, service: _ServiceDep) -> Response:
    await service.delete(principal.user_id, player_id)
    return Response(status_code=HTTPStatus.NO_CONTENT)
```

`model_dump(exclude_unset=True)` turns nested `EmergencyContact` into a dict: matches `FieldValue`. For `birth_date` it returns `date`; for `gender` returns `Gender`.

`src/api/providers.py`: add

```python
async def get_player_service(builder: BuilderDep) -> PlayerService:
    return builder.players()
```
`src/api/v1/router.py`: `api_router.include_router(players_router)`.

**Step 4:** Run `uv run ruff format . && uv run pytest tests/e2e/test_me_players.py -q && uv run mypy src tests`. Expected: PASS.

**Step 5: Commit**

```bash
git add -A
git commit -m "feat(players): add /me/players CRUD routes (TASK-001 P2)"
```

---

### Task 15: Child-trainer links (`POST/DELETE /me/players/{id}/trainers`)

**Files:**
- Modify: `src/services/players.py`, `src/api/v1/me/players.py`, `src/api/v1/me/player_schemas.py`
- Test: `tests/integration/test_player_service.py` (append), `tests/e2e/test_me_players.py` (append)

**Step 1: Write the failing tests**

Append to `tests/integration/test_player_service.py`:

```python
async def test__players__add_trainer_creates_then_reports_existing_then_reactivates(
    db_session: AsyncSession, builder: ServiceBuilder, linked_parent: User, trainer: User, hasher: PasswordHasher, clock: FrozenClock
) -> None:
    service = builder.players()
    created = await service.create(linked_parent.id, _new(clock), allow_duplicate=False)

    first, first_is_new = await service.add_trainer(linked_parent.id, created.profile.id, trainer.id)
    again, again_is_new = await service.add_trainer(linked_parent.id, created.profile.id, trainer.id)
    await service.remove_trainer(linked_parent.id, created.profile.id, trainer.id)
    back, back_is_new = await service.add_trainer(linked_parent.id, created.profile.id, trainer.id)

    assert (first_is_new, again_is_new, back_is_new) == (True, False, True)
    assert back.status is LinkStatus.ACTIVE and first.trainer_id == again.trainer_id


async def test__players__add_trainer_requires_the_trainer_to_be_linked_to_the_parent(
    builder: ServiceBuilder, linked_parent: User, clock: FrozenClock
) -> None:
    created = await builder.players().create(linked_parent.id, _new(clock), allow_duplicate=False)

    with raises(DomainError) as raised:
        await builder.players().add_trainer(linked_parent.id, created.profile.id, uuid4())

    assert raised.value.code is ErrorCode.NOT_FOUND


async def test__players__remove_trainer_blocked_by_commitments_and_unknown_link_is_404(
    builder: ServiceBuilder, linked_parent: User, trainer: User, rsvp: FakeRsvpGateway, clock: FrozenClock
) -> None:
    service = builder.players()
    created = await service.create(linked_parent.id, _new(clock, trainer_ids=[trainer.id]), allow_duplicate=False)
    rsvp.blocked.add((created.profile.id, trainer.id))

    with raises(DomainError) as blocked:
        await service.remove_trainer(linked_parent.id, created.profile.id, trainer.id)
    with raises(DomainError) as unknown:
        await service.remove_trainer(linked_parent.id, created.profile.id, uuid4())

    assert blocked.value.code is ErrorCode.ACTIVE_COMMITMENTS
    assert unknown.value.code is ErrorCode.NOT_FOUND
```

Append to `tests/e2e/test_me_players.py`:

```python
async def test__me_players__trainer_link_add_returns_201_then_200_and_delete_returns_204(
    client: AsyncClient, headers: dict[str, str]
) -> None:
    trainer_id = (await client.get("/api/v1/me/contexts", headers=headers)).json()["items"][0]["trainer_id"]
    player_id = (await client.post(_PLAYERS, json=_BODY, headers=headers)).json()["id"]
    url = f"{_PLAYERS}/{player_id}/trainers"

    created = await client.post(url, json={"trainer_id": trainer_id}, headers=headers)
    existing = await client.post(url, json={"trainer_id": trainer_id}, headers=headers)
    removed = await client.delete(f"{url}/{trainer_id}", headers=headers)
    removed_again = await client.delete(f"{url}/{trainer_id}", headers=headers)

    assert [created.status_code, existing.status_code] == [HTTPStatus.CREATED, HTTPStatus.OK]
    assert created.json()["business_name"] == "Acme Tennis"
    assert removed.status_code == HTTPStatus.NO_CONTENT
    assert removed_again.status_code == HTTPStatus.NOT_FOUND
```

**Step 2:** Run both. Expected: FAIL (`add_trainer` missing).

**Step 3: Implement** in `PlayerService` (public methods after `delete`):

```python
    async def add_trainer(
        self, owner_id: UUID, player_id: UUID, trainer_id: UUID
    ) -> tuple[LinkRow, bool]:
        """Returns the link and whether it is new (reactivation counts as new)."""
        async with self._uow.begin():
            await self.forbid_child(owner_id)
            profile = await self._owned(owner_id, player_id, for_update=True)
            if trainer_id not in await self._tenancy.player_trainer_ids(owner_id):
                raise _not_found()
            link = await self._players.get_link(trainer_id, profile.id, for_update=True)
            is_new = link is None or link.status is LinkStatus.INACTIVE
            if link is None:
                self._players.add_link(_new_link(trainer_id, profile.id, self._clock.now()))
            elif link.status is LinkStatus.INACTIVE:
                link.status = LinkStatus.ACTIVE
                link.linked_at = self._clock.now()
            rows = await self._players.links_for([profile.id])
            row = next(item for item in rows[profile.id] if item.trainer_id == trainer_id)
        if profile.login_user_id is not None:
            await self._cache.invalidate(profile.login_user_id)
        return row, is_new

    async def remove_trainer(self, owner_id: UUID, player_id: UUID, trainer_id: UUID) -> None:
        async with self._uow.begin():
            await self.forbid_child(owner_id)
            profile = await self._owned(owner_id, player_id, for_update=True)
            link = await self._players.get_link(trainer_id, profile.id, for_update=True)
            if link is None or link.status is not LinkStatus.ACTIVE:
                raise _not_found()
            await self._ensure_no_commitments(profile.id, trainer_id)
            link.status = LinkStatus.INACTIVE
        if profile.login_user_id is not None:
            await self._cache.invalidate(profile.login_user_id)
```

`src/api/v1/me/player_schemas.py`: `class AddTrainerLinkRequest(StrictRequest): trainer_id: UUID`.

Routes in `src/api/v1/me/players.py`:

```python
@router.post(
    "/{player_id}/trainers",
    response_model=TrainerLinkOut,
    summary="Link a dependent to one of my trainers",
    operation_id="players_add_trainer",
    responses=error_responses(ErrorCode.CHILD_FORBIDDEN, ErrorCode.NOT_FOUND),
)
async def add_trainer_link(
    player_id: UUID,
    body: AddTrainerLinkRequest,
    principal: _PlayerDep,
    service: _ServiceDep,
    response: Response,
) -> TrainerLinkOut:
    link, is_new = await service.add_trainer(principal.user_id, player_id, body.trainer_id)
    response.status_code = HTTPStatus.CREATED if is_new else HTTPStatus.OK
    return to_link_out(link)


@router.delete(
    "/{player_id}/trainers/{trainer_id}",
    status_code=HTTPStatus.NO_CONTENT,
    response_class=Response,
    summary="Unlink a dependent from a trainer (soft)",
    operation_id="players_remove_trainer",
    responses=error_responses(
        ErrorCode.CHILD_FORBIDDEN, ErrorCode.NOT_FOUND, ErrorCode.ACTIVE_COMMITMENTS
    ),
)
async def remove_trainer_link(
    player_id: UUID, trainer_id: UUID, principal: _PlayerDep, service: _ServiceDep
) -> Response:
    await service.remove_trainer(principal.user_id, player_id, trainer_id)
    return Response(status_code=HTTPStatus.NO_CONTENT)
```

**Step 4:** Run `uv run pytest tests/integration/test_player_service.py tests/e2e/test_me_players.py -q`. Expected: PASS.

**Step 5: Commit**

```bash
git add -A
git commit -m "feat(players): add child-trainer link management (TASK-001 P2)"
```

---

### Task 16: Child login (`POST /me/players/{id}/login`)

**Files:**
- Create: `src/services/child_login.py`, `tests/integration/test_child_login.py`
- Modify: `src/services/factory.py`, `src/api/providers.py`, `src/api/v1/me/players.py`, `src/api/v1/me/player_schemas.py`, `src/api/v1/auth/schemas.py` (`UserBrief.email`)

**Step 1: Write the failing tests**

`tests/integration/test_child_login.py`:

```python
from pytest import mark, raises
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.errors import DomainError, ErrorCode
from src.core.ports import JobName
from src.core.security import PasswordHasher
from src.models.enums import Role
from src.services.factory import ServiceBuilder
from tests.conftest import STRONG_PASSWORD
from tests.fakes.queue import InMemoryJobQueue
from tests.helpers import create_player_profile, create_user, read

pytestmark = mark.integration


async def _setup(db_session: AsyncSession, hasher: PasswordHasher):  # returns (parent, dependent)
    parent = await create_user(db_session, hasher, email="parent@example.com")
    dependent = await create_player_profile(db_session, parent, display_name="Kid", is_dependent=True)
    return parent, dependent


async def test__child_login__creates_user_with_synthetic_email_and_links_profile(
    db_session: AsyncSession, builder: ServiceBuilder, hasher: PasswordHasher, job_queue: InMemoryJobQueue
) -> None:
    parent, dependent = await _setup(db_session, hasher)

    result = await builder.child_logins().create(
        parent.id, dependent.id, username="kid.one", password=STRONG_PASSWORD, email=None
    )

    user = await read(db_session, lambda s: s.get(User, result.user_id))
    assert user is not None
    assert user.role is Role.PLAYER and user.username == "kid.one"
    assert user.email.startswith("child+") and user.email.endswith("@users.invalid")
    assert result.player_profile_id == dependent.id
    assert job_queue.sent == []  # a synthetic address gets no verification mail


async def test__child_login__real_email_queues_a_verification_mail(
    db_session: AsyncSession, builder: ServiceBuilder, hasher: PasswordHasher, job_queue: InMemoryJobQueue
) -> None:
    parent, dependent = await _setup(db_session, hasher)

    await builder.child_logins().create(
        parent.id, dependent.id, username="kid.two", password=STRONG_PASSWORD, email="kid@example.com"
    )

    assert [job.job for job in job_queue.sent] == [JobName.SEND_VERIFICATION_EMAIL]


async def test__child_login__second_login_and_taken_username_are_conflicts(
    db_session: AsyncSession, builder: ServiceBuilder, hasher: PasswordHasher
) -> None:
    parent, dependent = await _setup(db_session, hasher)
    other = await create_player_profile(db_session, parent, display_name="Sib", is_dependent=True)
    service = builder.child_logins()
    await service.create(parent.id, dependent.id, username="kid.one", password=STRONG_PASSWORD, email=None)

    with raises(DomainError) as second:
        await service.create(parent.id, dependent.id, username="kid.x", password=STRONG_PASSWORD, email=None)
    with raises(DomainError) as taken:
        await service.create(parent.id, other.id, username="kid.one", password=STRONG_PASSWORD, email=None)

    assert second.value.code is ErrorCode.INVALID_STATE_TRANSITION
    assert taken.value.code is ErrorCode.USERNAME_TAKEN


async def test__child_login__weak_password_and_foreign_profile_are_rejected(
    db_session: AsyncSession, builder: ServiceBuilder, hasher: PasswordHasher
) -> None:
    parent, dependent = await _setup(db_session, hasher)
    stranger = await create_user(db_session, hasher, email="stranger@example.com")

    with raises(DomainError) as weak:
        await builder.child_logins().create(parent.id, dependent.id, username="kid.one", password="password1234", email=None)
    with raises(DomainError) as foreign:
        await builder.child_logins().create(stranger.id, dependent.id, username="kid.one", password=STRONG_PASSWORD, email=None)

    assert weak.value.code is ErrorCode.WEAK_PASSWORD
    assert foreign.value.code is ErrorCode.NOT_FOUND
```

Add `from src.models.identity import User` and give `_setup` the return annotation `tuple[User, PlayerProfile]` (import `PlayerProfile`). Child cannot create a login for itself: that is covered by `forbid_child` and tested in e2e below.

e2e (append to `tests/e2e/test_me_players.py`):

```python
async def test__me_players__child_login_endpoint_lets_the_child_sign_in_and_blocks_child_actions(
    client: AsyncClient, headers: dict[str, str]
) -> None:
    player_id = (await client.post(_PLAYERS, json=_BODY, headers=headers)).json()["id"]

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
    assert created.json() == {"player_profile_id": player_id, "user_id": child["user"]["id"], "username": "mia.d"}
    assert child_create.status_code == HTTPStatus.FORBIDDEN
    assert child_create.json()["error_code"] == "CHILD_FORBIDDEN"
    assert me.status_code == HTTPStatus.OK  # UserBrief must accept the synthetic *.invalid email
```
(import `STRONG_PASSWORD` from `tests.conftest`.)

**Step 2:** Run. Expected: FAIL.

**Step 3: Implement**

`src/api/v1/auth/schemas.py`: change `UserBrief.email: EmailStr` to `email: str`. Reason: Pydantic's `EmailStr` rejects reserved TLDs such as `.invalid` during **response** validation, which would turn every child login into a 500. Remove the unused `EmailStr` import only if no other model uses it (`PasswordResetRequest` still does).

`src/services/child_login.py`:

```python
from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID, uuid7

from src.core.errors import DomainError, ErrorCode
from src.core.ports import JobName
from src.core.security import PasswordHasher
from src.db.session import UnitOfWork
from src.models.enums import OneTimeTokenPurpose, Role, UserStatus
from src.models.identity import Profile, User
from src.repositories.players import PlayerRepository
from src.repositories.users import UserRepository
from src.services.audit import AuditService
from src.services.players import PlayerService
from src.services.token_issuer import OneTimeTokenIssuer

_VERIFY_TTL = timedelta(hours=24)


@dataclass(frozen=True)
class ChildLogin:
    player_profile_id: UUID
    user_id: UUID
    username: str


class ChildLoginService:
    """Credentials for a dependent live on a separate users row (FR-036, D-07)."""

    def __init__(
        self,
        *,
        uow: UnitOfWork,
        users: UserRepository,
        players: PlayerRepository,
        player_service: PlayerService,
        hasher: PasswordHasher,
        issuer: OneTimeTokenIssuer,
        audit: AuditService,
    ) -> None:
        self._uow = uow
        self._users = users
        self._players = players
        self._player_service = player_service
        self._hasher = hasher
        self._issuer = issuer
        self._audit = audit

    async def create(
        self, owner_id: UUID, player_id: UUID, *, username: str, password: str, email: str | None
    ) -> ChildLogin:
        async with self._uow.begin():
            await self._player_service.forbid_child(owner_id)
            dependent = await self._players.get_owned_dependent(owner_id, player_id)
            if dependent is None:
                raise DomainError(ErrorCode.NOT_FOUND, "Not found.")
            if dependent.login_user_id is not None:
                raise DomainError(ErrorCode.INVALID_STATE_TRANSITION, "Dependent already has a login.")
            display_name = dependent.display_name
        # Policy and hashing run outside any transaction (CPU bound).
        await self._hasher.validate_policy(password, user_inputs=[username, display_name])
        password_hash = await self._hasher.hash(password)
        async with self._uow.begin():
            dependent = await self._players.get_owned_dependent(owner_id, player_id, for_update=True)
            owner_profile = await self._users.get_profile(owner_id)
            if dependent is None or owner_profile is None:
                raise DomainError(ErrorCode.NOT_FOUND, "Not found.")
            if dependent.login_user_id is not None:
                raise DomainError(ErrorCode.INVALID_STATE_TRANSITION, "Dependent already has a login.")
            user = User(
                id=uuid7(),
                email=email or f"child+{uuid7()}@users.invalid",
                username=username,
                password_hash=password_hash,
                role=Role.PLAYER,
                status=UserStatus.ACTIVE,
            )
            profile = Profile(
                user_id=user.id,
                first_name=dependent.display_name[:100],
                last_name=owner_profile.last_name,
                timezone=owner_profile.timezone,
            )
            self._users.add(user, profile)
            await self._users.flush()  # users row first: player_profiles.login_user_id references it
            dependent.login_user_id = user.id
            if email is not None:
                await self._issuer.issue(
                    user.id,
                    OneTimeTokenPurpose.EMAIL_VERIFY,
                    _VERIFY_TTL,
                    JobName.SEND_VERIFICATION_EMAIL,
                )
            self._audit.record(
                "player.child_login_created",
                actor_user_id=owner_id,
                target_type="player_profile",
                target_id=dependent.id,
            )
            return ChildLogin(dependent.id, user.id, username)
```

Add `async def flush(self) -> None: await self._session.flush()` to `UserRepository`. The `IntegrityError` for a duplicate username/email is raised at that flush and translated by `UnitOfWork` (Task 8).

Builder (`ServiceBuilder.child_logins`): 

```python
    def child_logins(self) -> ChildLoginService:
        return ChildLoginService(
            uow=self._uow(),
            users=UserRepository(self._session),
            players=PlayerRepository(self._session),
            player_service=self.players(),
            hasher=self._deps.hasher,
            issuer=self._issuer(),
            audit=self._audit(),
        )
```

Schemas (`player_schemas.py`):

```python
class CreateChildLogin(StrictRequest):
    email: EmailStr | None = None
    username: str = Field(min_length=3, max_length=40, pattern=r"^[a-z0-9._-]+$")
    password: Password


class ChildLoginResponse(BaseModel):
    player_profile_id: UUID
    user_id: UUID
    username: str
```
(imports `EmailStr`, `Password`.)

Route in `players.py`:

```python
@router.post(
    "/{player_id}/login",
    status_code=HTTPStatus.CREATED,
    response_model=ChildLoginResponse,
    summary="Create login credentials for a dependent",
    operation_id="players_create_login",
    responses=error_responses(
        ErrorCode.CHILD_FORBIDDEN, ErrorCode.NOT_FOUND, ErrorCode.USERNAME_TAKEN,
        ErrorCode.EMAIL_TAKEN, ErrorCode.WEAK_PASSWORD, ErrorCode.INVALID_STATE_TRANSITION,
    ),
)
async def create_child_login(
    player_id: UUID,
    body: CreateChildLogin,
    principal: _PlayerDep,
    service: Annotated[ChildLoginService, Depends(get_child_login_service)],
) -> ChildLoginResponse:
    result = await service.create(
        principal.user_id, player_id, username=body.username, password=body.password, email=body.email
    )
    return ChildLoginResponse(
        player_profile_id=result.player_profile_id, user_id=result.user_id, username=result.username
    )
```
Provider `get_child_login_service(builder) -> builder.child_logins()` in `providers.py`.

**Step 4:** Run `uv run ruff format . && uv run pytest -q && uv run mypy src tests`. Expected: PASS.

**Step 5: Commit**

```bash
git add -A
git commit -m "feat(players): add child login provisioning (TASK-001 P2)"
```

---

# Phase E: Availability

### Task 17: `AvailabilityService`, `check_conflict` and repositories

**Files:**
- Create: `src/repositories/availability.py`, `src/repositories/coaches.py`, `src/services/availability.py`, `tests/unit/test_availability_rules.py`, `tests/integration/test_availability_service.py`
- Modify: `src/services/factory.py` (`ServiceBuilder.availability`)

**Step 1: Write the failing tests**

`tests/unit/test_availability_rules.py` (decision P2-D1, boundaries from FR-042):

```python
from datetime import time

from pytest import mark, raises

from src.services.availability import Window, check_conflict, has_overlap

_MONDAY = 0
_WINDOW_16_18 = [Window(_MONDAY, time(16, 0), time(18, 0))]


@mark.parametrize(
    ("start", "end", "conflict"),
    [
        (time(15, 59), time(16, 0), True),  # ends where the window starts
        (time(15, 59), time(16, 1), True),  # sticks out by one minute on the left
        (time(16, 0), time(17, 0), False),  # starts exactly at the window start
        (time(17, 0), time(18, 0), False),  # ends exactly at the window end
        (time(17, 59), time(18, 1), True),  # sticks out by one minute on the right
        (time(18, 0), time(18, 1), True),  # starts where the window ends
    ],
)
def test__check_conflict__minute_boundaries_of_a_16_to_18_window(
    start: time, end: time, conflict: bool
) -> None:
    assert check_conflict(_WINDOW_16_18, weekday=_MONDAY, start=start, end=end) is conflict


def test__check_conflict__other_weekday_and_empty_week_conflict() -> None:
    assert check_conflict(_WINDOW_16_18, weekday=1, start=time(16, 0), end=time(17, 0)) is True
    assert check_conflict([], weekday=_MONDAY, start=time(16, 0), end=time(17, 0)) is True


def test__check_conflict__adjacent_available_windows_merge() -> None:
    windows = [Window(_MONDAY, time(10, 0), time(12, 0)), Window(_MONDAY, time(12, 0), time(14, 0))]

    assert check_conflict(windows, weekday=_MONDAY, start=time(11, 0), end=time(13, 0)) is False


def test__check_conflict__unavailable_window_wins_inside_an_available_one() -> None:
    windows = [
        Window(_MONDAY, time(10, 0), time(18, 0)),
        Window(_MONDAY, time(12, 0), time(13, 0), is_available=False),
    ]

    assert check_conflict(windows, weekday=_MONDAY, start=time(12, 30), end=time(14, 0)) is True
    assert check_conflict(windows, weekday=_MONDAY, start=time(13, 0), end=time(14, 0)) is False


def test__check_conflict__empty_slot_is_a_programming_error() -> None:
    with raises(ValueError):
        check_conflict(_WINDOW_16_18, weekday=_MONDAY, start=time(16, 0), end=time(16, 0))


@mark.parametrize(
    ("second", "expected"),
    [((time(11, 59), time(13, 0)), True), ((time(12, 0), time(13, 0)), False)],
)
def test__has_overlap__is_half_open(second: tuple[time, time], expected: bool) -> None:
    windows = [Window(1, time(10, 0), time(12, 0)), Window(1, *second)]

    assert has_overlap(windows) is expected


def test__has_overlap__other_weekdays_never_overlap() -> None:
    windows = [Window(1, time(10, 0), time(12, 0)), Window(2, time(10, 0), time(12, 0))]

    assert has_overlap(windows) is False
```

`tests/integration/test_availability_service.py`:

```python
from datetime import time

from pytest import mark, raises
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.errors import DomainError, ErrorCode
from src.core.security import PasswordHasher
from src.models.enums import Role
from src.services.availability import Window
from src.services.factory import ServiceBuilder
from tests.fakes.clock import FrozenClock
from tests.helpers import (
    create_coach,
    create_player_profile,
    create_trainer,
    create_user,
    link_player,
)

pytestmark = mark.integration

_MON_MORNING = Window(0, time(9, 0), time(11, 0))
_MON_EVENING = Window(0, time(18, 0), time(20, 0))


async def test__availability__replace_is_a_full_idempotent_replacement(
    db_session: AsyncSession, builder: ServiceBuilder, hasher: PasswordHasher
) -> None:
    player = await create_user(db_session, hasher, email="p@example.com")
    await create_player_profile(db_session, player)
    service = builder.availability()

    first = await service.replace_own(player.id, Role.PLAYER, [_MON_MORNING, _MON_EVENING])
    again = await service.replace_own(player.id, Role.PLAYER, [_MON_MORNING, _MON_EVENING])
    cleared = await service.replace_own(player.id, Role.PLAYER, [])

    assert [(w.start_time, w.end_time) for w in first.windows] == [(time(9), time(11)), (time(18), time(20))]
    assert [(w.start_time, w.end_time) for w in again.windows] == [(time(9), time(11)), (time(18), time(20))]
    assert cleared.windows == [] and first.timezone == "UTC"


async def test__availability__overlapping_request_is_rejected_before_the_database(
    db_session: AsyncSession, builder: ServiceBuilder, hasher: PasswordHasher
) -> None:
    player = await create_user(db_session, hasher, email="p@example.com")
    await create_player_profile(db_session, player)

    with raises(DomainError) as raised:
        await builder.availability().replace_own(
            player.id, Role.PLAYER, [_MON_MORNING, Window(0, time(10, 0), time(12, 0))]
        )

    assert raised.value.code is ErrorCode.OVERLAPPING_WINDOWS


async def test__availability__coach_times_follow_the_user_and_trainer_reads_them(
    db_session: AsyncSession, builder: ServiceBuilder, hasher: PasswordHasher
) -> None:
    trainer = await create_trainer(db_session, hasher)
    other = await create_trainer(db_session, hasher, email="o@example.com", slug="o")
    coach, coach_row = await create_coach(db_session, hasher, trainer)
    service = builder.availability()
    await service.replace_own(coach.id, Role.COACH, [_MON_MORNING])

    seen = await service.get_for_trainer_coach(trainer.id, coach_row.id)
    with raises(DomainError) as foreign:
        await service.get_for_trainer_coach(other.id, coach_row.id)

    assert len(seen.windows) == 1
    assert foreign.value.code is ErrorCode.NOT_FOUND


async def test__availability__trainer_reads_only_actively_linked_players_and_parent_owns_dependents(
    db_session: AsyncSession, builder: ServiceBuilder, hasher: PasswordHasher, clock: FrozenClock
) -> None:
    trainer = await create_trainer(db_session, hasher)
    other = await create_trainer(db_session, hasher, email="o@example.com", slug="o")
    parent = await create_user(db_session, hasher, email="parent@example.com")
    stranger = await create_user(db_session, hasher, email="s@example.com")
    kid = await create_player_profile(db_session, parent, display_name="Kid", is_dependent=True)
    await link_player(db_session, trainer, kid, linked_at=clock.now())
    service = builder.availability()

    await service.replace_dependent(parent.id, kid.id, [_MON_MORNING])
    seen = await service.get_for_trainer_player(trainer.id, kid.id)
    with raises(DomainError) as other_tenant:
        await service.get_for_trainer_player(other.id, kid.id)
    with raises(DomainError) as not_owner:
        await service.replace_dependent(stranger.id, kid.id, [_MON_MORNING])

    assert len(seen.windows) == 1
    assert other_tenant.value.code is ErrorCode.NOT_FOUND
    assert not_owner.value.code is ErrorCode.NOT_FOUND
```

**Step 2:** Run both. Expected: FAIL (ImportError).

**Step 3: Implement**

`src/repositories/availability.py`:

```python
from collections.abc import Sequence
from uuid import UUID, uuid7

from sqlalchemy import Text, delete, func, literal, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.enums import AvailabilitySubject
from src.models.profiles import AvailabilityWindow


class AvailabilityRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def list_for(
        self, subject_type: AvailabilitySubject, subject_id: UUID
    ) -> list[AvailabilityWindow]:
        result = await self._session.execute(
            select(AvailabilityWindow)
            .where(
                AvailabilityWindow.subject_type == subject_type,
                AvailabilityWindow.subject_id == subject_id,
            )
            .order_by(AvailabilityWindow.weekday, AvailabilityWindow.start_time)
            .execution_options(populate_existing=True)
        )
        return list(result.scalars())

    async def replace(
        self,
        subject_type: AvailabilitySubject,
        subject_id: UUID,
        windows: Sequence[tuple[int, object, object, bool]],
    ) -> None:
        raise NotImplementedError  # see below: typed version takes Window objects
```

Use the typed version instead (the sketch above is replaced by this):

```python
    async def replace(
        self, subject_type: AvailabilitySubject, subject_id: UUID, windows: Sequence[WindowRow]
    ) -> None:
        """Delete + insert under a per-subject advisory lock so concurrent PUTs serialize."""
        await self._session.execute(
            select(
                func.pg_advisory_xact_lock(
                    func.hashtextextended(literal(f"availability:{subject_type}:{subject_id}", Text), 0)
                )
            )
        )
        await self._session.execute(
            delete(AvailabilityWindow)
            .where(
                AvailabilityWindow.subject_type == subject_type,
                AvailabilityWindow.subject_id == subject_id,
            )
            .execution_options(synchronize_session=False)
        )
        self._session.add_all(
            AvailabilityWindow(
                id=uuid7(),
                subject_type=subject_type,
                subject_id=subject_id,
                weekday=window.weekday,
                start_time=window.start_time,
                end_time=window.end_time,
                is_available=window.is_available,
            )
            for window in windows
        )
        await self._session.flush()  # the GiST constraint fires here
```

with `WindowRow` being a `Protocol` with the four attributes, or simply import `Window` from `src.services.availability`? That would make repositories depend on services. Define the immutable value in the model layer instead: put `Window` in `src/models/profiles.py`? No: keep it a plain dataclass in `src/core/availability.py` (pure domain, no I/O) and import it from both the repository and the service:

`src/core/availability.py`:

```python
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import time


@dataclass(frozen=True)
class Window:
    weekday: int
    start_time: time
    end_time: time
    is_available: bool = True


def check_conflict(
    windows: Sequence[Window], *, weekday: int, start: time, end: time
) -> bool:
    """FR-042 (decision P2-D1). True when [start, end) overlaps an unavailable window or is not
    fully covered by the available windows of that weekday. Half-open, adjacent windows merge."""
    if start >= end:
        raise ValueError("start must be before end")
    same_day = [window for window in windows if window.weekday == weekday]
    if any(not w.is_available and w.start_time < end and start < w.end_time for w in same_day):
        return True
    covered_until = start
    for window in sorted((w for w in same_day if w.is_available), key=lambda w: w.start_time):
        if window.start_time > covered_until:
            break
        covered_until = max(covered_until, window.end_time)
        if covered_until >= end:
            return False
    return True


def has_overlap(windows: Sequence[Window]) -> bool:
    ordered = sorted(windows, key=lambda window: (window.weekday, window.start_time))
    return any(
        current.weekday == following.weekday and following.start_time < current.end_time
        for current, following in zip(ordered, ordered[1:], strict=False)
    )
```

Update the unit test import to `from src.core.availability import Window, check_conflict, has_overlap` (the test file name stays). The repository signature becomes `windows: Sequence[Window]` importing from `src.core.availability`; delete the `NotImplementedError` sketch.

`src/repositories/coaches.py` (extended in Task 20):

```python
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.profiles import CoachProfile


class CoachRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_for_trainer(self, trainer_id: UUID, coach_id: UUID) -> CoachProfile | None:
        """Tenant-scoped on purpose: there is no bare get(id)."""
        result = await self._session.execute(
            select(CoachProfile).where(
                CoachProfile.id == coach_id, CoachProfile.trainer_id == trainer_id
            )
        )
        return result.scalar_one_or_none()
```

`src/services/availability.py`:

```python
from dataclasses import dataclass
from uuid import UUID

from src.core.availability import Window, has_overlap
from src.core.errors import DomainError, ErrorCode
from src.db.session import UnitOfWork
from src.models.enums import AvailabilitySubject, Role
from src.models.profiles import AvailabilityWindow
from src.repositories.availability import AvailabilityRepository
from src.repositories.coaches import CoachRepository
from src.repositories.players import PlayerRepository
from src.repositories.users import UserRepository


@dataclass(frozen=True)
class Subject:
    type: AvailabilitySubject
    id: UUID
    timezone: str


@dataclass(frozen=True)
class Week:
    timezone: str
    windows: list[AvailabilityWindow]


class AvailabilityService:
    def __init__(
        self,
        *,
        uow: UnitOfWork,
        availability: AvailabilityRepository,
        players: PlayerRepository,
        coaches: CoachRepository,
        users: UserRepository,
    ) -> None:
        self._uow = uow
        self._availability = availability
        self._players = players
        self._coaches = coaches
        self._users = users

    async def get_own(self, user_id: UUID, role: Role) -> Week:
        async with self._uow.begin():
            return await self._read(await self._own_subject(user_id, role))

    async def replace_own(self, user_id: UUID, role: Role, windows: list[Window]) -> Week:
        _check_windows(windows)
        async with self._uow.begin():
            return await self._write(await self._own_subject(user_id, role), windows)

    async def get_dependent(self, owner_id: UUID, player_id: UUID) -> Week:
        async with self._uow.begin():
            return await self._read(await self._dependent_subject(owner_id, player_id))

    async def replace_dependent(
        self, owner_id: UUID, player_id: UUID, windows: list[Window]
    ) -> Week:
        _check_windows(windows)
        async with self._uow.begin():
            return await self._write(await self._dependent_subject(owner_id, player_id), windows)

    async def get_for_trainer_player(self, trainer_id: UUID, player_id: UUID) -> Week:
        async with self._uow.begin():
            profile = await self._players.get_linked_player(trainer_id, player_id)
            if profile is None:
                raise _not_found()
            subject = Subject(
                AvailabilitySubject.PLAYER, profile.id, await self._timezone(profile.owner_user_id)
            )
            return await self._read(subject)

    async def get_for_trainer_coach(self, trainer_id: UUID, coach_id: UUID) -> Week:
        async with self._uow.begin():
            coach = await self._coaches.get_for_trainer(trainer_id, coach_id)
            if coach is None:
                raise _not_found()
            subject = Subject(
                AvailabilitySubject.COACH, coach.user_id, await self._timezone(coach.user_id)
            )
            return await self._read(subject)

    async def _own_subject(self, user_id: UUID, role: Role) -> Subject:
        timezone = await self._timezone(user_id)
        if role is Role.COACH:
            return Subject(AvailabilitySubject.COACH, user_id, timezone)  # decision P2-D2
        profile = await self._players.own_profile(user_id)
        if profile is None:
            raise _not_found()
        return Subject(AvailabilitySubject.PLAYER, profile.id, timezone)

    async def _dependent_subject(self, owner_id: UUID, player_id: UUID) -> Subject:
        profile = await self._players.get_owned_dependent(owner_id, player_id)
        if profile is None:
            raise _not_found()
        return Subject(AvailabilitySubject.PLAYER, profile.id, await self._timezone(owner_id))

    async def _timezone(self, user_id: UUID) -> str:
        profile = await self._users.get_profile(user_id)
        return profile.timezone if profile else "UTC"

    async def _read(self, subject: Subject) -> Week:
        return Week(subject.timezone, await self._availability.list_for(subject.type, subject.id))

    async def _write(self, subject: Subject, windows: list[Window]) -> Week:
        await self._availability.replace(subject.type, subject.id, windows)
        return await self._read(subject)


def _check_windows(windows: list[Window]) -> None:
    if has_overlap(windows):
        raise DomainError(ErrorCode.OVERLAPPING_WINDOWS, "Availability windows overlap.")


def _not_found() -> DomainError:
    return DomainError(ErrorCode.NOT_FOUND, "Not found.")
```

Builder:

```python
    def availability(self) -> AvailabilityService:
        return AvailabilityService(
            uow=self._uow(),
            availability=AvailabilityRepository(self._session),
            players=PlayerRepository(self._session),
            coaches=CoachRepository(self._session),
            users=UserRepository(self._session),
        )
```

**Step 4:** Run `uv run ruff format . && uv run pytest tests/unit/test_availability_rules.py tests/integration/test_availability_service.py -q && uv run mypy src tests`. Expected: PASS.

**Step 5: Commit**

```bash
git add -A
git commit -m "feat(availability): add week replace/read service and check_conflict (TASK-001 P2)"
```

---

### Task 18: Availability routes and the trainer router

**Files:**
- Create: `src/api/v1/common/availability.py`, `src/api/v1/me/availability.py`, `src/api/v1/trainer/__init__.py`, `src/api/v1/trainer/routes.py`, `tests/e2e/test_availability_routes.py`
- Modify: `src/api/providers.py`, `src/api/v1/router.py`, `src/api/v1/me/players.py` (two routes)

**Step 1: Write the failing tests** `tests/e2e/test_availability_routes.py`

```python
from http import HTTPStatus

from httpx import AsyncClient
from pytest import mark
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.security import PasswordHasher
from tests.e2e.conftest import bearer, login
from tests.fakes.clock import FrozenClock
from tests.helpers import (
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

    put = await client.put(_ME, json={"windows": [_WINDOW, _WINDOW | {"start_time": "11:00", "end_time": "12:30"}]}, headers=headers)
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

    overlap = await client.put(_ME, json={"windows": [_WINDOW, _WINDOW | {"start_time": "10:00", "end_time": "12:00"}]}, headers=headers)
    inverted = await client.put(_ME, json={"windows": [_WINDOW | {"start_time": "12:00", "end_time": "11:00"}]}, headers=headers)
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

    put = await client.put(f"/api/v1/me/players/{kid.id}/availability", json={"windows": [_WINDOW]}, headers=parent_headers)
    read_back = await client.get(f"/api/v1/me/players/{kid.id}/availability", headers=parent_headers)
    seen = await client.get(f"/api/v1/trainer/players/{kid.id}/availability", headers=trainer_headers)
    hidden = await client.get(f"/api/v1/trainer/players/{kid.id}/availability", headers=other_headers)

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
    seen = await client.get(f"/api/v1/trainer/coaches/{coach_row.id}/availability", headers=await _headers(client, trainer.email))
    hidden = await client.get(f"/api/v1/trainer/coaches/{coach_row.id}/availability", headers=await _headers(client, other.email))

    assert len(seen.json()["windows"]) == 1
    assert hidden.status_code == HTTPStatus.NOT_FOUND


async def test__availability__trainer_cannot_use_me_availability_and_player_cannot_use_trainer_routes(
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
```

**Step 2:** Run. Expected: FAIL (404 routes).

**Step 3: Implement**

`src/api/v1/common/availability.py`:

```python
from datetime import time
from typing import Self
from uuid import UUID

from pydantic import BaseModel, Field, model_validator

from src.api.v1.common.schemas import StrictRequest, Timezone
from src.core.availability import Window
from src.services.availability import Week


class AvailabilityWindowIn(StrictRequest):
    weekday: int = Field(ge=0, le=6, description="0 = Monday")
    start_time: time
    end_time: time
    is_available: bool = True

    @model_validator(mode="after")
    def _ordered(self) -> Self:
        if self.start_time >= self.end_time:
            raise ValueError("start_time must be before end_time")
        return self


class ReplaceAvailabilityRequest(StrictRequest):
    windows: list[AvailabilityWindowIn] = Field(max_length=70)

    def to_windows(self) -> list[Window]:
        return [
            Window(item.weekday, item.start_time, item.end_time, item.is_available)
            for item in self.windows
        ]


class AvailabilityWindowOut(BaseModel):
    id: UUID
    weekday: int
    start_time: time
    end_time: time
    is_available: bool


class AvailabilityResponse(BaseModel):
    timezone: Timezone
    windows: list[AvailabilityWindowOut]


def to_availability_response(week: Week) -> AvailabilityResponse:
    return AvailabilityResponse(
        timezone=week.timezone,
        windows=[
            AvailabilityWindowOut(
                id=row.id,
                weekday=row.weekday,
                start_time=row.start_time,
                end_time=row.end_time,
                is_available=row.is_available,
            )
            for row in week.windows
        ],
    )
```

`src/api/v1/me/availability.py`:

```python
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends

from src.api.deps import Principal, require_role
from src.api.providers import get_availability_service
from src.api.v1.common.availability import (
    AvailabilityResponse,
    ReplaceAvailabilityRequest,
    to_availability_response,
)
from src.api.v1.common.responses import error_responses
from src.core.errors import ErrorCode
from src.models.enums import Role
from src.services.availability import AvailabilityService

router = APIRouter(tags=["availability"])

_OwnerDep = Annotated[Principal, Depends(require_role(Role.PLAYER, Role.COACH))]
_ParentDep = Annotated[Principal, Depends(require_role(Role.PLAYER))]
_ServiceDep = Annotated[AvailabilityService, Depends(get_availability_service)]
_ERRORS = error_responses(ErrorCode.NOT_FOUND, ErrorCode.OVERLAPPING_WINDOWS, ErrorCode.VALIDATION_ERROR)


@router.get("/me/availability", response_model=AvailabilityResponse, operation_id="availability_get_own", responses=_ERRORS)
async def get_own(principal: _OwnerDep, service: _ServiceDep) -> AvailabilityResponse:
    return to_availability_response(await service.get_own(principal.user_id, principal.role))


@router.put("/me/availability", response_model=AvailabilityResponse, operation_id="availability_replace_own", responses=_ERRORS)
async def replace_own(
    body: ReplaceAvailabilityRequest, principal: _OwnerDep, service: _ServiceDep
) -> AvailabilityResponse:
    week = await service.replace_own(principal.user_id, principal.role, body.to_windows())
    return to_availability_response(week)


@router.get("/me/players/{player_id}/availability", response_model=AvailabilityResponse, operation_id="availability_get_dependent", responses=_ERRORS)
async def get_dependent(player_id: UUID, principal: _ParentDep, service: _ServiceDep) -> AvailabilityResponse:
    return to_availability_response(await service.get_dependent(principal.user_id, player_id))


@router.put("/me/players/{player_id}/availability", response_model=AvailabilityResponse, operation_id="availability_replace_dependent", responses=_ERRORS)
async def replace_dependent(
    player_id: UUID, body: ReplaceAvailabilityRequest, principal: _ParentDep, service: _ServiceDep
) -> AvailabilityResponse:
    week = await service.replace_dependent(principal.user_id, player_id, body.to_windows())
    return to_availability_response(week)
```

`src/api/v1/trainer/routes.py` (extended in Tasks 19 and 20). Router-level dependencies make every route here trainer-only and tenant-scoped (the guard test in Task 25 relies on that):

```python
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends

from src.api.deps import Principal, TenantScope, require_role, require_tenant_scope
from src.api.providers import get_availability_service
from src.api.v1.common.availability import AvailabilityResponse, to_availability_response
from src.api.v1.common.responses import error_responses
from src.core.errors import ErrorCode
from src.models.enums import Role
from src.services.availability import AvailabilityService

router = APIRouter(
    prefix="/trainer",
    tags=["trainer"],
    dependencies=[Depends(require_role(Role.TRAINER)), Depends(require_tenant_scope)],
)

_ScopeDep = Annotated[TenantScope, Depends(require_tenant_scope)]
_AvailabilityDep = Annotated[AvailabilityService, Depends(get_availability_service)]


@router.get(
    "/players/{player_id}/availability",
    response_model=AvailabilityResponse,
    summary="Availability of a linked player",
    operation_id="trainer_player_availability",
    responses=error_responses(ErrorCode.NOT_FOUND, ErrorCode.FORBIDDEN),
)
async def player_availability(
    player_id: UUID, scope: _ScopeDep, service: _AvailabilityDep
) -> AvailabilityResponse:
    return to_availability_response(await service.get_for_trainer_player(scope.trainer_id, player_id))


@router.get(
    "/coaches/{coach_id}/availability",
    response_model=AvailabilityResponse,
    summary="Availability of one of my coaches",
    operation_id="trainer_coach_availability",
    responses=error_responses(ErrorCode.NOT_FOUND, ErrorCode.FORBIDDEN),
)
async def coach_availability(
    coach_id: UUID, scope: _ScopeDep, service: _AvailabilityDep
) -> AvailabilityResponse:
    return to_availability_response(await service.get_for_trainer_coach(scope.trainer_id, coach_id))
```
Remove the unused `Principal` import.

`src/api/providers.py`: add `get_availability_service` (returns `builder.availability()`). `src/api/v1/router.py`: include `availability_router` (me) and `trainer_router`.

**Step 4:** Run `uv run ruff format . && uv run pytest tests/e2e/test_availability_routes.py -q && uv run mypy src tests`. Expected: PASS.

**Step 5: Commit**

```bash
git add -A
git commit -m "feat(availability): add availability and trainer read routes (TASK-001 P2)"
```

---

# Phase F: ShareLinks, coaches, registration

### Task 19: ShareLink repository, service, trainer routes and public preview

**Files:**
- Create: `src/repositories/share_links.py`, `src/repositories/trainers.py`, `src/services/share_links.py`, `src/api/v1/trainer/share_links.py`, `src/api/v1/public/routes.py`, `tests/unit/test_share_link_rules.py`, `tests/integration/test_share_link_service.py`, `tests/e2e/test_share_links.py`
- Modify: `src/services/factory.py`, `src/api/providers.py`, `src/api/v1/router.py`, `src/api/v1/trainer/routes.py` (include sub-router)

Contract (api-designer-spec): `POST /trainer/share-links`, `GET /trainer/share-links`, `DELETE /trainer/share-links/{id}` (soft revoke), `GET /public/share-links/{token}` (no auth, rate limited, never reveals why a link is unusable beyond `valid=false`).

**Step 1: Write the failing tests**

`tests/unit/test_share_link_rules.py` (pure `is_redeemable`):

```python
from datetime import UTC, datetime, timedelta

from pytest import mark

from src.models.enums import ShareLinkKind
from src.services.share_links import is_redeemable

_NOW = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)


@mark.parametrize(
    ("kind", "expires_in", "use_count", "revoked", "expected"),
    [
        (ShareLinkKind.PLAYER_STATIC, None, 500, False, True),  # static links never expire or run out
        (ShareLinkKind.PLAYER_STATIC, None, 0, True, False),
        (ShareLinkKind.COACH_UNIQUE, timedelta(hours=1), 0, False, True),
        (ShareLinkKind.COACH_UNIQUE, timedelta(hours=1), 1, False, False),  # single use
        (ShareLinkKind.COACH_UNIQUE, timedelta(seconds=0), 0, False, False),  # expires_at == now is expired
        (ShareLinkKind.COACH_UNIQUE, timedelta(hours=-1), 0, False, False),
    ],
)
def test__is_redeemable__rules_per_kind(
    kind: ShareLinkKind, expires_in: timedelta | None, use_count: int, revoked: bool, expected: bool
) -> None:
    expires_at = _NOW + expires_in if expires_in is not None else None
    revoked_at = _NOW if revoked else None

    assert is_redeemable(kind, expires_at, revoked_at, use_count, _NOW) is expected
```

`tests/integration/test_share_link_service.py`:

```python
from datetime import timedelta

from pytest import fixture, mark, raises
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.errors import DomainError, ErrorCode
from src.core.security import PasswordHasher
from src.models.enums import ShareLinkKind
from src.models.identity import User
from src.services.factory import ServiceBuilder
from src.services.share_links import NewShareLink
from tests.fakes.clock import FrozenClock
from tests.helpers import create_coach, create_trainer, create_user

pytestmark = mark.integration


@fixture
async def trainer(db_session: AsyncSession, hasher: PasswordHasher) -> User:
    return await create_trainer(db_session, hasher)


async def test__share_links__static_player_link_is_idempotent_per_trainer(
    builder: ServiceBuilder, trainer: User
) -> None:
    service = builder.share_links()

    first = await service.create(trainer.id, NewShareLink(ShareLinkKind.PLAYER_STATIC))
    second = await service.create(trainer.id, NewShareLink(ShareLinkKind.PLAYER_STATIC))

    assert first.token == second.token and first.link.id == second.link.id


async def test__share_links__coach_link_needs_future_expiry_and_gets_a_fresh_token(
    builder: ServiceBuilder, trainer: User, clock: FrozenClock
) -> None:
    service = builder.share_links()
    request = NewShareLink(ShareLinkKind.COACH_UNIQUE, expires_at=clock.now() + timedelta(days=2))

    one = await service.create(trainer.id, request)
    two = await service.create(trainer.id, request)
    with raises(DomainError) as past:
        await service.create(
            trainer.id, NewShareLink(ShareLinkKind.COACH_UNIQUE, expires_at=clock.now() - timedelta(minutes=1))
        )

    assert one.token != two.token and len(one.token) >= 40
    assert past.value.code is ErrorCode.VALIDATION_ERROR


async def test__share_links__coach_link_for_an_active_coach_email_is_a_conflict(
    db_session: AsyncSession, builder: ServiceBuilder, trainer: User, hasher: PasswordHasher, clock: FrozenClock
) -> None:
    coach, _ = await create_coach(db_session, hasher, trainer, email="coach@example.com")

    with raises(DomainError) as raised:
        await builder.share_links().create(
            trainer.id,
            NewShareLink(ShareLinkKind.COACH_UNIQUE, expires_at=clock.now() + timedelta(days=1), target_email=coach.email),
        )

    assert raised.value.code is ErrorCode.COACH_ALREADY_ASSIGNED


async def test__share_links__token_is_stored_hashed_and_preview_never_leaks_other_data(
    db_session: AsyncSession, builder: ServiceBuilder, trainer: User
) -> None:
    service = builder.share_links()
    created = await service.create(trainer.id, NewShareLink(ShareLinkKind.PLAYER_STATIC))

    preview = await service.preview(created.token)
    unknown = await service.preview("x" * 43)

    assert created.link.token_hash != created.token
    assert (preview.valid, preview.business_name, preview.kind) == (True, "Acme Tennis", ShareLinkKind.PLAYER_STATIC)
    assert (unknown.valid, unknown.business_name) == (False, None)


async def test__share_links__revoke_is_tenant_scoped_and_listing_is_paginated(
    db_session: AsyncSession, builder: ServiceBuilder, trainer: User, hasher: PasswordHasher, clock: FrozenClock
) -> None:
    other = await create_trainer(db_session, hasher, email="o@example.com", slug="o")
    service = builder.share_links()
    created = await service.create(trainer.id, NewShareLink(ShareLinkKind.PLAYER_STATIC))

    with raises(DomainError) as foreign:
        await service.revoke(other.id, created.link.id)
    await service.revoke(trainer.id, created.link.id)
    await service.revoke(trainer.id, created.link.id)  # idempotent
    preview = await service.preview(created.token)
    rows, _ = await service.list_links(trainer.id, PageRequest(limit=10, after=None))

    assert foreign.value.code is ErrorCode.NOT_FOUND
    assert preview.valid is False
    assert [row.revoked_at is not None for row in rows] == [True]
```
(import `PageRequest` from `src.core.pagination`.)

`tests/e2e/test_share_links.py`:

```python
from http import HTTPStatus

from httpx import AsyncClient
from pytest import mark
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.security import PasswordHasher
from tests.e2e.conftest import bearer, login
from tests.helpers import create_trainer, create_user

pytestmark = mark.integration

_LINKS = "/api/v1/trainer/share-links"


async def test__share_links_api__create_preview_list_and_revoke_round_trip(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    trainer = await create_trainer(db_session, hasher)
    headers = bearer((await login(client, trainer.email))["access_token"])

    created = await client.post(_LINKS, json={"kind": "player_static"}, headers=headers)
    token = created.json()["token"]
    preview = await client.get(f"/api/v1/public/share-links/{token}")
    listed = await client.get(_LINKS, headers=headers)
    revoked = await client.delete(f"{_LINKS}/{created.json()['id']}", headers=headers)
    preview_after = await client.get(f"/api/v1/public/share-links/{token}")

    assert created.status_code == HTTPStatus.CREATED
    assert created.json()["url"].endswith(token)
    assert preview.json() == {"valid": True, "kind": "player_static", "business_name": "Acme Tennis", "logo_url": None}
    assert [item["id"] for item in listed.json()["items"]] == [created.json()["id"]]
    assert "token" not in listed.json()["items"][0]  # the plaintext is shown exactly once
    assert revoked.status_code == HTTPStatus.NO_CONTENT
    assert preview_after.json() == {"valid": False, "kind": None, "business_name": None, "logo_url": None}


async def test__share_links_api__shape_errors_and_roles(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    trainer = await create_trainer(db_session, hasher)
    player = await create_user(db_session, hasher, email="p@example.com")
    headers = bearer((await login(client, trainer.email))["access_token"])
    player_headers = bearer((await login(client, player.email))["access_token"])

    coach_without_expiry = await client.post(_LINKS, json={"kind": "coach_unique"}, headers=headers)
    static_with_expiry = await client.post(
        _LINKS, json={"kind": "player_static", "expires_at": "2030-01-01T00:00:00Z"}, headers=headers
    )
    forbidden = await client.post(_LINKS, json={"kind": "player_static"}, headers=player_headers)

    assert coach_without_expiry.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert static_with_expiry.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert forbidden.status_code == HTTPStatus.FORBIDDEN
```

**Step 2:** Run all three. Expected: FAIL (ImportError / 404).

**Step 3: Implement**

`src/repositories/share_links.py`:

```python
from datetime import datetime
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.pagination import PageRequest
from src.models.enums import ShareLinkKind
from src.models.profiles import ShareLink, ShareLinkEvent
from src.repositories.keyset import keyset_after


class ShareLinkRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    def add(self, link: ShareLink) -> None:
        self._session.add(link)

    def add_event(self, event: ShareLinkEvent) -> None:
        self._session.add(event)

    async def get_by_hash(self, token_hash: str, *, for_update: bool = False) -> ShareLink | None:
        statement = select(ShareLink).where(ShareLink.token_hash == token_hash)
        if for_update:
            statement = statement.with_for_update().execution_options(populate_existing=True)
        return (await self._session.execute(statement)).scalar_one_or_none()

    async def get_for_trainer(self, trainer_id: UUID, link_id: UUID) -> ShareLink | None:
        result = await self._session.execute(
            select(ShareLink).where(ShareLink.id == link_id, ShareLink.trainer_id == trainer_id)
        )
        return result.scalar_one_or_none()

    async def active_static(self, trainer_id: UUID) -> ShareLink | None:
        result = await self._session.execute(
            select(ShareLink).where(
                ShareLink.trainer_id == trainer_id,
                ShareLink.kind == ShareLinkKind.PLAYER_STATIC,
                ShareLink.revoked_at.is_(None),
            )
        )
        return result.scalar_one_or_none()

    async def list_for_trainer(self, trainer_id: UUID, page: PageRequest) -> list[ShareLink]:
        result = await self._session.execute(
            select(ShareLink)
            .where(ShareLink.trainer_id == trainer_id, keyset_after(ShareLink.created_at, ShareLink.id, page.after))
            .order_by(ShareLink.created_at, ShareLink.id)
            .limit(page.fetch_size)
        )
        return list(result.scalars())

    async def claim_use(self, link_id: UUID) -> bool:
        """Conditional increment: a single-use coach link can be claimed exactly once, even
        if the row lock is ever dropped. Returns False when somebody else got there first."""
        result = await self._session.execute(
            update(ShareLink)
            .where(
                ShareLink.id == link_id,
                (ShareLink.kind == ShareLinkKind.PLAYER_STATIC) | (ShareLink.use_count == 0),
            )
            .values(use_count=ShareLink.use_count + 1)
            .returning(ShareLink.id)
        )
        return result.scalar_one_or_none() is not None
```
(`datetime` import unused: drop.) The one-active-static rule is the partial unique index from Task 3 (`uq_share_links_one_static_per_trainer`); `create` is idempotent by reading first, and a lost race surfaces as the same row on retry. To make the race harmless add to the service: catch nothing, because the unique index violation maps to a 500 unless translated, so add `"uq_share_links_one_static_per_trainer"` handling inside `create` via `INSERT ... ON CONFLICT DO NOTHING` is overkill; instead take `pg_advisory_xact_lock(hashtextextended('share_static:'||trainer_id,0))` through `ShareLinkRepository.lock_static(trainer_id)` before the read. Implement `lock_static` exactly like the lock in `AvailabilityRepository.replace` (one helper `advisory_lock(session, key)` in `src/repositories/locks.py` used by both; refactor Task 17's repository to call it).

`src/repositories/trainers.py`:

```python
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.profiles import TrainerProfile


class TrainerRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get(self, trainer_id: UUID) -> TrainerProfile | None:
        result = await self._session.execute(select(TrainerProfile).where(TrainerProfile.user_id == trainer_id))
        return result.scalar_one_or_none()
```

`src/services/share_links.py`:

```python
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID, uuid7

from src.core.errors import DomainError, ErrorCode, ErrorDetailData
from src.core.pagination import Cursor, PageRequest, build_page
from src.core.ports import Clock, ObjectStorage
from src.core.security import generate_opaque_token, hash_token
from src.db.session import UnitOfWork
from src.models.enums import ShareLinkKind
from src.models.profiles import ShareLink
from src.repositories.coaches import CoachRepository
from src.repositories.share_links import ShareLinkRepository
from src.repositories.trainers import TrainerRepository


@dataclass(frozen=True)
class NewShareLink:
    kind: ShareLinkKind
    expires_at: datetime | None = None
    target_email: str | None = None


@dataclass(frozen=True)
class CreatedShareLink:
    link: ShareLink
    token: str  # plaintext, returned once


@dataclass(frozen=True)
class SharePreview:
    valid: bool
    kind: ShareLinkKind | None = None
    business_name: str | None = None
    logo_url: str | None = None


def is_redeemable(
    kind: ShareLinkKind,
    expires_at: datetime | None,
    revoked_at: datetime | None,
    use_count: int,
    now: datetime,
) -> bool:
    if revoked_at is not None:
        return False
    if kind is ShareLinkKind.PLAYER_STATIC:
        return True
    return expires_at is not None and expires_at > now and use_count == 0


class ShareLinkService:
    def __init__(
        self,
        *,
        uow: UnitOfWork,
        links: ShareLinkRepository,
        trainers: TrainerRepository,
        coaches: CoachRepository,
        storage: ObjectStorage,
        clock: Clock,
    ) -> None:
        self._uow = uow
        self._links = links
        self._trainers = trainers
        self._coaches = coaches
        self._storage = storage
        self._clock = clock

    async def create(self, trainer_id: UUID, data: NewShareLink) -> CreatedShareLink:
        now = self._clock.now()
        if data.kind is ShareLinkKind.COACH_UNIQUE and (data.expires_at is None or data.expires_at <= now):
            raise DomainError(
                ErrorCode.VALIDATION_ERROR,
                "expires_at must be in the future.",
                details=[ErrorDetailData("expires_at", "Must be in the future.", "invalid_expiry")],
            )
        async with self._uow.begin():
            if data.kind is ShareLinkKind.PLAYER_STATIC:
                await self._links.lock_static(trainer_id)
                existing = await self._links.active_static(trainer_id)
                if existing is not None:
                    return CreatedShareLink(existing, _reveal(existing))
            elif data.target_email and await self._coaches.is_active_coach_email(data.target_email):
                raise DomainError(ErrorCode.COACH_ALREADY_ASSIGNED, "That user is already an active coach.")
            token = generate_opaque_token()
            link = ShareLink(
                id=uuid7(),
                trainer_id=trainer_id,
                kind=data.kind,
                token_hash=hash_token(token),
                token_ciphertext=None,
                expires_at=data.expires_at,
                target_email=data.target_email.lower() if data.target_email else None,
            )
            self._links.add(link)
            return CreatedShareLink(link, token)
```

The static link must be re-displayable (a trainer copies the same URL repeatedly), but only the hash is stored. Decision: store the static token's ciphertext, like delivery tokens (Task 12 pattern), in a nullable `token_ciphertext` column, written by `encrypt_delivery(key, token, row_id=link.id)`. Therefore: add the column `token_ciphertext: bytes | None` to `ShareLink` (Task 2 model) and to migration `0002` (Task 3) now, and give the service a `delivery_key: str` constructor argument. `_reveal(link)` decrypts it with `decrypt_delivery(key, link.token_ciphertext, row_id=link.id)`. For coach links the ciphertext stays `None`, the token is shown once. Update the Task 2 model, Task 3 migration and its constraint tests accordingly when implementing this task (a one-line column, no behaviour change in the constraint tests). `_reveal` is a method, not a free function, in the final code.

Remaining methods of `ShareLinkService`:

```python
    async def list_links(self, trainer_id: UUID, page: PageRequest) -> tuple[list[ShareLink], str | None]:
        async with self._uow.begin():
            rows = await self._links.list_for_trainer(trainer_id, page)
        return build_page(rows, page.limit, key=lambda row: Cursor(row.created_at, row.id))

    async def revoke(self, trainer_id: UUID, link_id: UUID) -> None:
        async with self._uow.begin():
            link = await self._links.get_for_trainer(trainer_id, link_id)
            if link is None:
                raise DomainError(ErrorCode.NOT_FOUND, "Not found.")
            if link.revoked_at is None:
                link.revoked_at = self._clock.now()

    async def preview(self, token: str) -> SharePreview:
        async with self._uow.begin():
            link = await self._links.get_by_hash(hash_token(token))
            if link is None or not is_redeemable(
                link.kind, link.expires_at, link.revoked_at, link.use_count, self._clock.now()
            ):
                return SharePreview(valid=False)
            trainer = await self._trainers.get(link.trainer_id)
            if trainer is None:
                return SharePreview(valid=False)
            logo = self._storage.url_for(trainer.logo_key) if trainer.logo_key else None
            return SharePreview(True, link.kind, trainer.business_name, logo)
```
`CoachRepository.is_active_coach_email(email)`: `select(exists().join users ... where lower(users.email)==email.lower() and coach_profiles.is_active)`. Put the join on `User.email` (CITEXT, so `==` is case-insensitive already).

Routes. Schemas in `src/api/v1/trainer/share_link_schemas.py`:

```python
class CreateShareLinkRequest(StrictRequest):
    kind: ShareLinkKind
    expires_at: AwareDatetime | None = None
    target_email: EmailStr | None = None

    @model_validator(mode="after")
    def _shape(self) -> Self:
        coach = self.kind is ShareLinkKind.COACH_UNIQUE
        if coach and self.expires_at is None:
            raise ValueError("expires_at is required for coach_unique links")
        if not coach and (self.expires_at is not None or self.target_email is not None):
            raise ValueError("expires_at and target_email are only valid for coach_unique links")
        return self


class ShareLinkOut(BaseModel):
    id: UUID
    kind: ShareLinkKind
    expires_at: datetime | None
    target_email: str | None
    use_count: int
    revoked_at: datetime | None
    created_at: datetime


class CreatedShareLinkOut(ShareLinkOut):
    token: str
    url: str


class SharePreviewOut(BaseModel):
    valid: bool
    kind: ShareLinkKind | None
    business_name: str | None
    logo_url: str | None
```

`url` is `f"{settings.public_base_url}/join/{token}"`: add `public_base_url: str = "http://localhost:3000"` to `Settings` (`APP_PUBLIC_BASE_URL`), exposed to the route through `ServiceDeps.settings` (the route receives `Settings` via `get_settings` dependency already present in P1; reuse it). The routes (`POST` 201, `GET` list, `DELETE` 204) live in `src/api/v1/trainer/share_links.py` with `_ScopeDep` as in Task 18; the public route lives in `src/api/v1/public/routes.py` with `RateRule("share_preview_ip", 60, 60)` added to `src/core/rate_limit.py` and enforced through the same limiter dependency pattern `auth/routes.py` uses for login. Include the share-link router into `trainer/routes.py` via `router.include_router(...)` so the router-level guards apply.

**Step 4:** Run `uv run ruff format . && uv run pytest tests/unit/test_share_link_rules.py tests/integration/test_share_link_service.py tests/e2e/test_share_links.py tests/integration/test_migrations.py -q && uv run mypy src tests`. Expected: PASS.

**Step 5: Commit**

```bash
git add -A
git commit -m "feat(share-links): trainer share links with hashed tokens and public preview (TASK-001 P2)"
```

---

### Task 20: Coaches (own profile, public coach, trainer list and deactivate)

**Files:**
- Modify: `src/repositories/coaches.py`, `src/services/factory.py`, `src/api/providers.py`, `src/api/v1/trainer/routes.py` (or a new `coaches.py` sub-router), `src/api/v1/me/routes.py`, `src/api/v1/router.py`
- Create: `src/services/coaches.py`, `src/api/v1/coaches/routes.py`, `src/api/v1/coaches/schemas.py`, `tests/integration/test_coach_service.py`, `tests/e2e/test_coaches.py`

Endpoints (api-designer-spec): `GET/PATCH /me/coach-profile` (role coach), `GET /coaches/{id}` (public profile within an authenticated tenant), `GET /trainer/coaches` (paginated), `POST /trainer/coaches/{id}/deactivate`.

**Step 1: Write the failing tests**

`tests/integration/test_coach_service.py`:

```python
async def test__coaches__trainer_lists_only_own_coaches_and_deactivation_is_audited(...)
```
Write these concrete cases (same fixtures style as Task 13):

1. `test__coaches__list_returns_only_the_trainers_coaches_with_keyset_paging`: two trainers, two coaches under the first, one under the second; first trainer lists with `limit=1` and gets 1 item plus a cursor, then the rest; the second trainer's coach never appears.
2. `test__coaches__deactivate_sets_inactive_audits_and_invalidates_principal_cache`: after `deactivate(trainer.id, coach_row.id)` assert `is_active is False`, an `audit_log` row with action `coach.deactivated` and `target_id == coach_row.id`, and that `PrincipalCache.get(coach.id, trainer.id)` is `None` (prime it via `put` before). Use `redis` fixture.
3. `test__coaches__deactivate_is_idempotent_and_foreign_trainer_gets_not_found`.
4. `test__coaches__update_own_profile_changes_bio_and_specialties_and_requires_active_coach`: an inactive coach calling `update_own` gets `FORBIDDEN`.
5. `test__coaches__deactivated_coach_loses_tenant_validity`: after `deactivate`, `TenantContextService.is_valid(coach, trainer.id)` is `False` (ties back to Task 5).

`tests/e2e/test_coaches.py`:

```python
async def test__coaches_api__own_profile_roundtrip_and_trainer_list_and_deactivate_then_token_is_refused(...)
```
Flow: trainer creates coach via helper; coach logs in; `PATCH /me/coach-profile {"bio": "Ex pro", "specialties": ["serve"]}` returns 200 with the same values on `GET`; trainer `GET /trainer/coaches` lists it; `POST /trainer/coaches/{id}/deactivate` returns 204; the coach's old access token now gets 401 or 403 on `GET /me/coach-profile` (principal cache invalidated, tenant invalid, the P1 `require_tenant_scope` rule); the coach can still log in but `/auth/switch-context` to the trainer returns 404 `CONTEXT_NOT_LINKED`. Also `GET /coaches/{id}` for a coach of another trainer returns 404.

Run them: FAIL (ImportError/404).

**Step 2/3: Implement**

`CoachRepository` additions:

```python
    async def get_by_user(self, user_id: UUID) -> CoachProfile | None  # active row, FOR UPDATE optional
    async def list_for_trainer(self, trainer_id: UUID, page: PageRequest) -> list[CoachProfile]
    async def is_active_coach_email(self, email: str) -> bool
```
`list_for_trainer` uses `keyset_after(CoachProfile.created_at, CoachProfile.id, page.after)`; `get_by_user` filters `is_active` and `FOR UPDATE` when asked.

`CoachService` (`src/services/coaches.py`): constructor takes `uow`, `coaches`, `users`, `audit: AuditService`, `principal_cache`. Methods:
- `get_own(user_id) -> CoachView` and `update_own(user_id, changes: Mapping[str, str | list[str] | None]) -> CoachView`; both raise `FORBIDDEN` when there is no active coach row. Editable fields: `bio` (max 2 000), `specialties` (max 20 items, each max 60), `hourly_rate_note` is NOT stored (D10 keeps profile fields minimal: the coach row has `bio`, `specialties`, `photo_key`).
- `get_for_trainer(trainer_id, coach_id)` and `list_for_trainer(trainer_id, page)`.
- `deactivate(trainer_id, coach_id, *, ctx)`: inside the transaction load via `get_for_trainer` (404 otherwise), set `is_active=False` if active (idempotent), `self._audit.record("coach.deactivated", actor_user_id=trainer_id, target_type="coach_profile", target_id=coach.id, ctx=ctx)`. After the transaction `await self._cache.invalidate(coach.user_id)` (user-wide generation bump so every cached (user, trainer) principal dies). The audit write is inside the same transaction as the state change.
- `CoachView` bundles the `CoachProfile`, the user's display name and the avatar URL (`ObjectStorage.url_for`) so the schema layer stays a plain mapper. Name comes from `UserRepository.get_profile`.

Schemas (`coaches/schemas.py`): `CoachProfileResponse(id, user_id, display_name, avatar_url, bio, specialties, is_active, created_at)`, `UpdateCoachProfile(StrictRequest)` with `bio: str | None = Field(None, max_length=2000)` and `specialties: list[Annotated[str, StringConstraints(max_length=60)]] | None = Field(None, max_length=20)`; use the same not-null-when-set validator as `UpdateDependent` (a `bio: null` clears it, which is allowed, so the validator only forbids `specialties: null`).

Routes:
- `GET/PATCH /me/coach-profile` in `src/api/v1/me/routes.py`, `require_role(Role.COACH)`.
- `GET /coaches/{coach_id}`: `require_role(Role.PLAYER, Role.COACH, Role.TRAINER)` + `require_tenant_scope`, so the tenant claim bounds the lookup: `service.get_for_trainer(scope.trainer_id, coach_id)`.
- `GET /trainer/coaches` and `POST /trainer/coaches/{coach_id}/deactivate` (204) in `src/api/v1/trainer/coaches.py`, included into the trainer router.

Builder: `coaches()`; provider `get_coach_service`.

**Step 4:** Run `uv run ruff format . && uv run pytest tests/integration/test_coach_service.py tests/e2e/test_coaches.py -q && uv run mypy src tests`. Expected: PASS.

**Step 5: Commit**

```bash
git add -A
git commit -m "feat(coaches): coach profile, trainer roster and audited deactivation (TASK-001 P2)"
```

---

### Task 21: Registration (`POST /auth/register`) with share-link redemption and welcome mail

Revised 2026-12-23 against the merged code (Task 19, migrations `0001`..`0004`) and `specs/api-designer-spec.md`. Decisions P2-D13..D19 apply.

**Contract**

`POST /api/v1/auth/register?share_code=<code>` (also accepts `camp_submission_id`, which is a P4 stub)

| Caller | Body | Success |
|:---|:---|:---|
| anonymous, `player_static` | `email, password, first_name, last_name, timezone`, optional `phone` | `201 AuthResponse`: player account, own player profile, trainer link |
| anonymous, `coach_unique` (email = `target_email`) | same | `201 AuthResponse`: coach account and `coach_profiles` row |
| authenticated player, `player_static` | none, or `{"player_profile_ids": [...]}` | `200 RegistrationResult` |
| authenticated coach, `coach_unique` | none | `200 RegistrationResult` with `linked_player_profile_ids: []` |

There is no signup without a code. Errors: `404 SHARE_LINK_INVALID` / `NOT_FOUND`; `403 CHILD_CANNOT_REDEEM` / `EMAIL_NOT_VERIFIED` / `LINK_EMAIL_MISMATCH` / `PASSWORD_CHANGE_REQUIRED`; `409 ACCOUNT_EXISTS` / `WRONG_LINK_KIND` / `COACH_ALREADY_ASSIGNED`; `422 VALIDATION_ERROR` / `WEAK_PASSWORD`; `401`; `429`; `502 NOT_AVAILABLE`.

**What already exists (do not recreate)**

- `ShareLink.code` (stored as is, no hashing), `is_active`, `expires_at`, `max_uses`, `use_count`.
- `redeemable_share_link_clause(now)` in `src/repositories/tenancy.py`: the only definition of "redeemable" (TASK-002 R-02).
- `ShareLinkEventKind.REGISTERED`. The DB CHECK allows only `opened` and `registered`, and events have no `user_id`.
- `UserRepository.lock_active_trainer_for_share`, all error codes used above, `JobName.SEND_WELCOME_EMAIL`, `EmailTemplate.WELCOME`.
- `UnitOfWork` translates `uq_users_email` to `EMAIL_TAKEN` and `uq_coach_one_active_trainer` to `COACH_ALREADY_ASSIGNED`.
- No migration is needed.

**Lock order (load-bearing for Task 22):** caller's `users` row `FOR UPDATE` (authenticated only) -> trainer's `users` row `FOR SHARE` -> `share_links` row `FOR UPDATE` -> profile and link rows. Do not reorder.

#### Task 21.1: Welcome mail job

**Files:**
- Modify: `src/jobs/identity_jobs.py`, `src/jobs/worker.py`
- Test: `tests/integration/test_identity_jobs.py`

**Step 1: Write the failing tests.** Add above the helpers, import `send_welcome_email` from `src.jobs.identity_jobs` and `UserStatus` from `src.models.enums`.

```python
@mark.parametrize(
    ("status", "email", "expected_recipients"),
    [
        (UserStatus.ACTIVE, "player@example.com", ["player@example.com"]),
        (UserStatus.INACTIVE, "player@example.com", []),
        (UserStatus.ACTIVE, "child+1@users.invalid", []),
    ],
)
async def test__send_welcome_email__mails_only_an_active_user_with_a_mailbox(
    db_session: AsyncSession,
    settings: Settings,
    clock: FrozenClock,
    hasher: PasswordHasher,
    session_factory_for_jobs: object,
    status: UserStatus,
    email: str,
    expected_recipients: list[str],
) -> None:
    user = await create_user(db_session, hasher, email=email, status=status)
    sender = RecordingEmailSender()

    await send_welcome_email(
        _ctx(session_factory_for_jobs, sender, settings, clock), user_id=str(user.id)
    )

    assert [(mail.to, mail.template) for mail in sender.sent] == [
        (recipient, EmailTemplate.WELCOME) for recipient in expected_recipients
    ]


async def test__send_welcome_email__delivery_failure_is_retried(
    db_session: AsyncSession,
    settings: Settings,
    clock: FrozenClock,
    hasher: PasswordHasher,
    session_factory_for_jobs: object,
) -> None:
    user = await create_user(db_session, hasher)
    sender = RecordingEmailSender(fail_times=1)

    with raises(Retry):
        await send_welcome_email(
            _ctx(session_factory_for_jobs, sender, settings, clock), user_id=str(user.id)
        )
```

**Step 2:** `uv run pytest tests/integration/test_identity_jobs.py -q`. Expected: FAIL (ImportError).

**Step 3: Implement.** In `identity_jobs.py` import `UserStatus` and `is_synthetic_email` (`src.core.synthetic_email`), add the public job next to the other email jobs:

```python
async def send_welcome_email(ctx: Mapping[str, Any], *, user_id: str) -> None:
    """Carries no secret, so the job takes the user id and reads the address at send time."""
    settings: Settings = ctx["settings"]
    sender: EmailSender = ctx["email_sender"]
    session_factory: SessionFactory = ctx["session_factory"]
    async with session_factory() as session, session.begin():
        user = await UserRepository(session).get_by_id(UUID(user_id))
        recipient = user.email if user and user.status is UserStatus.ACTIVE else None
    if recipient is None or is_synthetic_email(recipient):
        _logger.info("job.skipped", user_id=user_id)
        return
    try:
        await sender.send(
            to=recipient, template=EmailTemplate.WELCOME, link=settings.frontend_base_url
        )
    except EmailDeliveryError as exc:
        _retry_or_give_up(ctx, exc, user_id=user_id)
```

Generalise the retry helper and change its one existing call in `_send` to `_retry_or_give_up(ctx, exc, ott_id=ott_id)`:

```python
def _retry_or_give_up(ctx: Mapping[str, Any], exc: EmailDeliveryError, **log_fields: str) -> None:
    attempt = int(ctx.get("job_try", 1))
    if attempt >= _MAX_TRIES:
        _logger.error("job.dead_letter", attempts=attempt, **log_fields)
        return
    raise Retry(defer=_BACKOFF_BASE_SECONDS**attempt) from exc
```

In `worker.py` import `send_welcome_email` and add it to `WorkerSettings.functions`. The jobs now differ in keyword arguments, so mypy needs an explicit element type (import `Awaitable`, `Callable` from `collections.abc`):

```python
    functions: list[Callable[..., Awaitable[None]]] = [
        send_password_reset,
        send_verification_email,
        send_trainer_invite,
        send_welcome_email,
    ]
```

**Step 4:** `uv run pytest tests/integration/test_identity_jobs.py -q && uv run mypy src tests`. Expected: PASS.

**Step 5: Commit**

```bash
git add src/jobs tests/integration/test_identity_jobs.py
git commit -m "feat(jobs): welcome email job (TASK-001 P2)"
```

#### Task 21.2: `RegistrationService`

**Files:**
- Create: `src/services/registration.py`, `tests/integration/test_registration_service.py`
- Modify: `src/repositories/share_links.py`, `src/repositories/players.py`, `src/repositories/coaches.py`, `src/services/share_links.py`, `src/services/factory.py`

**Step 1: Write the failing tests** (`tests/integration/test_registration_service.py`)

```python
from datetime import timedelta
from uuid import UUID, uuid4

from pytest import fixture, mark, raises
from pytest_mock import MockerFixture
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.errors import DomainError, ErrorCode
from src.core.ports import JobName
from src.core.security import PasswordHasher
from src.models.audit import AuditLog
from src.models.enums import LinkStatus, Role, ShareLinkEventKind, ShareLinkKind, UserStatus
from src.models.identity import User
from src.models.profiles import (
    CoachProfile,
    PlayerProfile,
    ShareLink,
    ShareLinkEvent,
    TrainerPlayerLink,
)
from src.repositories.share_links import ShareLinkRepository
from src.repositories.users import UserRepository
from src.services.factory import ServiceBuilder
from src.services.registration import NewAccount, Redemption, RegistrationService
from tests.conftest import STRONG_PASSWORD
from tests.fakes.clock import FrozenClock
from tests.fakes.queue import InMemoryJobQueue
from tests.helpers import (
    create_coach,
    create_player_profile,
    create_share_link,
    create_trainer,
    create_user,
    link_player,
    make_ctx,
    read,
)

pytestmark = mark.integration

_EMAIL = "new@example.com"


@fixture
async def trainer(db_session: AsyncSession, hasher: PasswordHasher) -> User:
    return await create_trainer(db_session, hasher)


@fixture
async def static_link(db_session: AsyncSession, trainer: User) -> ShareLink:
    return await create_share_link(db_session, trainer)


@fixture
async def coach_link(db_session: AsyncSession, trainer: User, clock: FrozenClock) -> ShareLink:
    return await create_share_link(
        db_session,
        trainer,
        kind=ShareLinkKind.COACH_UNIQUE,
        target_email=_EMAIL,
        expires_at=clock.now() + timedelta(days=7),
    )


async def test__registration__player_signup_builds_the_graph_and_queues_both_mails(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    trainer: User,
    static_link: ShareLink,
    job_queue: InMemoryJobQueue,
) -> None:
    result = await builder.registration().register(static_link.code, _account(), make_ctx())

    profile = (await _rows(db_session, PlayerProfile))[0]
    link = (await _rows(db_session, TrainerPlayerLink))[0]
    event = (await _rows(db_session, ShareLinkEvent))[0]
    audit = (await _rows(db_session, AuditLog))[0]
    assert (result.user.role, result.tokens.trainer_id) == (Role.PLAYER, trainer.id)
    assert (profile.owner_user_id, profile.is_dependent, profile.display_name) == (
        result.user.id,
        False,
        "Nina Player",
    )
    assert (link.trainer_id, link.player_profile_id, link.share_link_id) == (
        trainer.id,
        profile.id,
        static_link.id,
    )
    assert event.kind is ShareLinkEventKind.REGISTERED
    assert (audit.action, audit.target_id) == ("share_link.redeemed", static_link.id)
    assert await _use_count(db_session, static_link.id) == 1
    assert {item.job for item in job_queue.sent} == {
        JobName.SEND_WELCOME_EMAIL,
        JobName.SEND_VERIFICATION_EMAIL,
    }


async def test__registration__coach_signup_creates_the_coach_and_uses_up_the_link(
    db_session: AsyncSession, builder: ServiceBuilder, trainer: User, coach_link: ShareLink
) -> None:
    service = builder.registration()
    # A rolled-back call expires loaded rows, so plain values are read up front.
    code, trainer_id = coach_link.code, trainer.id

    result = await service.register(code, _account("New@Example.com"), make_ctx())
    user_id, role = result.user.id, result.user.role
    with raises(DomainError) as raised:
        await service.register(code, _account(), make_ctx())

    coach = (await _rows(db_session, CoachProfile))[0]
    assert (role, coach.user_id, coach.trainer_id) == (
        Role.COACH,
        user_id,
        trainer_id,
    )
    assert await _rows(db_session, PlayerProfile) == []
    assert raised.value.code is ErrorCode.SHARE_LINK_INVALID


async def test__registration__coach_link_rejects_another_email(
    db_session: AsyncSession, builder: ServiceBuilder, coach_link: ShareLink
) -> None:
    link_id = coach_link.id

    with raises(DomainError) as raised:
        await builder.registration().register(
            coach_link.code, _account("other@example.com"), make_ctx()
        )

    assert raised.value.code is ErrorCode.LINK_EMAIL_MISMATCH
    assert await _use_count(db_session, link_id) == 0


@mark.parametrize("case", ["unknown", "malformed", "inactive", "expired", "exhausted", "trainer"])
async def test__registration__unusable_code_is_one_error_and_creates_nothing(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    trainer: User,
    clock: FrozenClock,
    case: str,
) -> None:
    link = await create_share_link(
        db_session,
        trainer,
        kind=ShareLinkKind.COACH_UNIQUE,
        target_email=_EMAIL,
        expires_at=clock.now() + timedelta(days=1),
        use_count=1 if case == "exhausted" else 0,
        is_active=case != "inactive",
    )
    code = {"unknown": "a" * 22, "malformed": "bad\x00code"}.get(case, link.code)
    if case == "expired":
        clock.advance(timedelta(days=1))
    if case == "trainer":
        async with db_session.begin():
            locked = await UserRepository(db_session).get_for_update(trainer.id)
            assert locked is not None
            locked.status = UserStatus.INACTIVE

    with raises(DomainError) as raised:
        await builder.registration().register(code, _account(), make_ctx())

    assert raised.value.code is ErrorCode.SHARE_LINK_INVALID
    assert [user.id for user in await _rows(db_session, User)] == [trainer.id]


async def test__registration__existing_email_is_account_exists_with_a_hint(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    static_link: ShareLink,
    hasher: PasswordHasher,
) -> None:
    await create_user(db_session, hasher, email=_EMAIL)

    link_id = static_link.id

    with raises(DomainError) as raised:
        await builder.registration().register(static_link.code, _account(), make_ctx())

    assert raised.value.code is ErrorCode.ACCOUNT_EXISTS
    assert raised.value.details == {"action": "login_then_redeem"}
    assert await _use_count(db_session, link_id) == 0


async def test__registration__lost_email_race_is_account_exists(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    static_link: ShareLink,
    hasher: PasswordHasher,
    mocker: MockerFixture,
) -> None:
    await create_user(db_session, hasher, email=_EMAIL)
    # Simulates the other registration committing between the check and the insert.
    mocker.patch.object(UserRepository, "find_by_email", return_value=None)

    with raises(DomainError) as raised:
        await builder.registration().register(static_link.code, _account(), make_ctx())

    assert raised.value.code is ErrorCode.ACCOUNT_EXISTS


async def test__registration__weak_password_writes_nothing(
    db_session: AsyncSession, builder: ServiceBuilder, static_link: ShareLink
) -> None:
    link_id = static_link.id

    with raises(DomainError) as raised:
        await builder.registration().register(
            static_link.code, _account(password="password1234"), make_ctx()
        )

    assert raised.value.code is ErrorCode.WEAK_PASSWORD
    assert await _use_count(db_session, link_id) == 0


async def test__registration__new_account_cannot_claim_dependents(
    builder: ServiceBuilder, static_link: ShareLink
) -> None:
    with raises(DomainError) as raised:
        await builder.registration().register(
            static_link.code, _account(player_profile_ids=(uuid4(),)), make_ctx()
        )

    assert raised.value.code is ErrorCode.NOT_FOUND


async def test__redeem__links_own_and_dependent_profiles_once(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    trainer: User,
    static_link: ShareLink,
    hasher: PasswordHasher,
) -> None:
    parent = await create_user(db_session, hasher, email_verified=True)
    own = await create_player_profile(db_session, parent)
    child = await create_player_profile(db_session, parent, display_name="Kid", is_dependent=True)
    service = builder.registration()

    first = await _redeem(service, static_link, parent, (child.id,))
    second = await _redeem(service, static_link, parent, (child.id,))

    assert (first.trainer_id, first.linked_player_profile_ids, first.already_linked) == (
        trainer.id,
        [own.id, child.id],
        False,
    )
    assert (second.linked_player_profile_ids, second.already_linked) == ([], True)
    assert await _use_count(db_session, static_link.id) == 1


async def test__redeem__reactivates_an_ended_link(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    trainer: User,
    static_link: ShareLink,
    hasher: PasswordHasher,
    clock: FrozenClock,
) -> None:
    player = await create_user(db_session, hasher, email_verified=True)
    own = await create_player_profile(db_session, player)
    await link_player(db_session, trainer, own, status=LinkStatus.INACTIVE, linked_at=clock.now())

    result = await _redeem(builder.registration(), static_link, player)

    links = await _rows(db_session, TrainerPlayerLink)
    assert result.linked_player_profile_ids == [own.id]
    assert [(link.status, link.share_link_id) for link in links] == [
        (LinkStatus.ACTIVE, static_link.id)
    ]


async def test__redeem__foreign_dependent_is_not_found_and_nothing_is_linked(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    static_link: ShareLink,
    hasher: PasswordHasher,
) -> None:
    parent = await create_user(db_session, hasher, email_verified=True)
    stranger = await create_user(db_session, hasher, email="s@example.com")
    foreign = await create_player_profile(db_session, stranger, is_dependent=True)

    with raises(DomainError) as raised:
        await _redeem(builder.registration(), static_link, parent, (foreign.id,))

    assert raised.value.code is ErrorCode.NOT_FOUND
    assert await _rows(db_session, TrainerPlayerLink) == []


async def test__redeem__child_login_is_refused_before_the_verification_check(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    static_link: ShareLink,
    hasher: PasswordHasher,
) -> None:
    parent = await create_user(db_session, hasher, email="p@example.com")
    child = await create_user(db_session, hasher, email="child+1@users.invalid")
    await create_player_profile(db_session, parent, is_dependent=True, login_user=child)

    with raises(DomainError) as raised:
        await _redeem(builder.registration(), static_link, child)

    assert raised.value.code is ErrorCode.CHILD_CANNOT_REDEEM


async def test__redeem__unverified_email_is_refused(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    static_link: ShareLink,
    hasher: PasswordHasher,
) -> None:
    player = await create_user(db_session, hasher)

    with raises(DomainError) as raised:
        await _redeem(builder.registration(), static_link, player)

    assert raised.value.code is ErrorCode.EMAIL_NOT_VERIFIED


@mark.parametrize(
    ("role", "kind"),
    [
        (Role.PLAYER, ShareLinkKind.COACH_UNIQUE),
        (Role.COACH, ShareLinkKind.PLAYER_STATIC),
        (Role.TRAINER, ShareLinkKind.PLAYER_STATIC),
    ],
)
async def test__redeem__role_and_kind_mismatch_is_wrong_link_kind(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    trainer: User,
    hasher: PasswordHasher,
    clock: FrozenClock,
    role: Role,
    kind: ShareLinkKind,
) -> None:
    user = await create_user(db_session, hasher, email=_EMAIL, role=role, email_verified=True)
    link = await create_share_link(
        db_session,
        trainer,
        kind=kind,
        target_email=_EMAIL if kind is ShareLinkKind.COACH_UNIQUE else None,
        expires_at=clock.now() + timedelta(days=1) if kind is ShareLinkKind.COACH_UNIQUE else None,
    )

    with raises(DomainError) as raised:
        await _redeem(builder.registration(), link, user)

    assert raised.value.code is ErrorCode.WRONG_LINK_KIND


async def test__redeem__coach_under_another_trainer_is_already_assigned(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    coach_link: ShareLink,
    hasher: PasswordHasher,
) -> None:
    other = await create_trainer(db_session, hasher, email="o@example.com", slug="o")
    coach, _ = await create_coach(db_session, hasher, other, email=_EMAIL)

    link_id = coach_link.id

    with raises(DomainError) as raised:
        await _redeem(builder.registration(), coach_link, coach)

    assert raised.value.code is ErrorCode.COACH_ALREADY_ASSIGNED
    assert await _use_count(db_session, link_id) == 0


async def test__redeem__deactivated_coach_joins_the_new_trainer(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    trainer: User,
    coach_link: ShareLink,
    hasher: PasswordHasher,
) -> None:
    other = await create_trainer(db_session, hasher, email="o@example.com", slug="o")
    coach, _ = await create_coach(db_session, hasher, other, email=_EMAIL, is_active=False)

    result = await _redeem(builder.registration(), coach_link, coach)

    rows = await _rows(db_session, CoachProfile)
    assert (result.trainer_id, result.already_linked) == (trainer.id, False)
    assert [row.trainer_id for row in rows if row.is_active] == [trainer.id]


async def test__share_link_repository__claim_use_refuses_an_exhausted_link(
    db_session: AsyncSession, trainer: User, clock: FrozenClock
) -> None:
    link = await create_share_link(
        db_session,
        trainer,
        kind=ShareLinkKind.COACH_UNIQUE,
        expires_at=clock.now() + timedelta(days=1),
        use_count=1,
    )

    async with db_session.begin():
        claimed = await ShareLinkRepository(db_session).claim_use(link.id, now=clock.now())

    assert claimed is False


def _account(
    email: str = _EMAIL,
    *,
    password: str = STRONG_PASSWORD,
    player_profile_ids: tuple[UUID, ...] = (),
) -> NewAccount:
    return NewAccount(
        email=email,
        password=password,
        first_name="Nina",
        last_name="Player",
        phone=None,
        timezone="Europe/Minsk",
        player_profile_ids=player_profile_ids,
    )


async def _redeem(
    service: RegistrationService,
    link: ShareLink,
    user: User,
    player_profile_ids: tuple[UUID, ...] = (),
) -> Redemption:
    return await service.redeem(
        link.code, user_id=user.id, player_profile_ids=player_profile_ids, ctx=make_ctx()
    )


async def _rows[T](session: AsyncSession, model: type[T]) -> list[T]:
    async def query(inner: AsyncSession) -> list[T]:
        statement = select(model).execution_options(populate_existing=True)
        return list((await inner.execute(statement)).scalars())

    return await read(session, query)


async def _use_count(session: AsyncSession, link_id: UUID) -> int:
    async def query(inner: AsyncSession) -> int:
        statement = select(ShareLink.use_count).where(ShareLink.id == link_id)
        return (await inner.execute(statement)).scalar_one()

    return await read(session, query)
```

**Step 2:** `uv run pytest tests/integration/test_registration_service.py -q`. Expected: FAIL (`ModuleNotFoundError: src.services.registration`).

**Step 3: Repository additions**

`src/repositories/share_links.py` (import `update` from `sqlalchemy`):

```python
    async def find_trainer_id(self, code: str) -> UUID | None:
        """Unlocked: only tells redemption which trainer row to lock first."""
        result = await self._session.execute(
            select(ShareLink.trainer_id).where(ShareLink.code == code)
        )
        return result.scalar_one_or_none()

    async def lock_redeemable(self, code: str, *, now: datetime) -> ShareLink | None:
        """`FOR UPDATE`. PostgreSQL re-checks the predicate after waiting for a competing lock."""
        result = await self._session.execute(
            select(ShareLink)
            .where(ShareLink.code == code, redeemable_share_link_clause(now))
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        return result.scalar_one_or_none()

    async def claim_use(self, link_id: UUID, *, now: datetime) -> bool:
        """Second guard behind the row lock: a SQL increment, never read-modify-write."""
        result = await self._session.execute(
            update(ShareLink)
            .where(ShareLink.id == link_id, redeemable_share_link_clause(now))
            .values(use_count=ShareLink.use_count + 1)
            .returning(ShareLink.id)
        )
        return result.scalar_one_or_none() is not None
```

`src/repositories/players.py`:

```python
    async def flush(self) -> None:
        """No ORM relationship ties a link to its profile, so the profile is flushed first."""
        await self._session.flush()
```

`src/repositories/coaches.py`:

```python
    def add(self, coach: CoachProfile) -> None:
        self._session.add(coach)
```

`src/services/share_links.py`: add the public function below (above the private helpers) and use it in `preview` instead of `_CODE_SHAPE.fullmatch(code) is None`:

```python
def is_code_shaped(code: str) -> bool:
    """A code outside the alphabet cannot exist; a NUL byte would also fail in PostgreSQL."""
    return _CODE_SHAPE.fullmatch(code) is not None
```

**Step 4: Service** (`src/services/registration.py`)

```python
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID, uuid7

from src.core.context import RequestContext
from src.core.errors import DomainError, ErrorCode
from src.core.ports import Clock, JobName, JobQueue
from src.core.security import PasswordHasher
from src.db.session import UnitOfWork
from src.models.enums import (
    LinkSource,
    LinkStatus,
    OneTimeTokenPurpose,
    Role,
    ShareLinkEventKind,
    ShareLinkKind,
    UserStatus,
)
from src.models.identity import Profile, User
from src.models.profiles import (
    CoachProfile,
    PlayerProfile,
    ShareLink,
    ShareLinkEvent,
    TrainerPlayerLink,
)
from src.repositories.coaches import CoachRepository
from src.repositories.players import PlayerRepository
from src.repositories.share_links import ShareLinkRepository
from src.repositories.users import UserRepository
from src.services.audit import AuditService
from src.services.auth import AuthResult
from src.services.principal_cache import PrincipalCache, invalidate_after_commit
from src.services.sessions import SessionService
from src.services.share_links import is_code_shaped
from src.services.token_issuer import OneTimeTokenIssuer

_AUDIT_REDEEMED = "share_link.redeemed"


@dataclass(frozen=True)
class NewAccount:
    email: str
    password: str
    first_name: str
    last_name: str
    phone: str | None
    timezone: str
    player_profile_ids: Sequence[UUID] = ()


@dataclass(frozen=True)
class Redemption:
    trainer_id: UUID
    linked_player_profile_ids: list[UUID]  # created or reactivated by this call
    already_linked: bool


class RegistrationService:
    """Share-link redemption for new and existing accounts (FR-030)."""

    def __init__(
        self,
        *,
        uow: UnitOfWork,
        queue: JobQueue,
        users: UserRepository,
        links: ShareLinkRepository,
        players: PlayerRepository,
        coaches: CoachRepository,
        sessions: SessionService,
        hasher: PasswordHasher,
        issuer: OneTimeTokenIssuer,
        audit: AuditService,
        principal_cache: PrincipalCache,
        clock: Clock,
        verify_ttl: timedelta,
    ) -> None:
        self._uow = uow
        self._queue = queue
        self._users = users
        self._links = links
        self._players = players
        self._coaches = coaches
        self._sessions = sessions
        self._hasher = hasher
        self._issuer = issuer
        self._audit = audit
        self._cache = principal_cache
        self._clock = clock
        self._verify_ttl = verify_ttl

    async def register(self, code: str, account: NewAccount, ctx: RequestContext) -> AuthResult:
        _require_code_shape(code)
        # Policy and hashing run outside any transaction (CPU bound).
        await self._hasher.validate_policy(
            account.password,
            user_inputs=[account.email, account.first_name, account.last_name],
        )
        password_hash = await self._hasher.hash(account.password)
        try:
            async with self._uow.begin():
                return await self._create_account(code, account, password_hash, ctx)
        except DomainError as exc:
            if exc.code is ErrorCode.EMAIL_TAKEN:  # lost the race on uq_users_email
                raise _account_exists() from exc
            raise

    async def redeem(
        self,
        code: str,
        *,
        user_id: UUID,
        player_profile_ids: Sequence[UUID],
        ctx: RequestContext,
        act_user_id: UUID | None = None,
    ) -> Redemption:
        """Existing account. Idempotent: a repeat changes nothing and does not count as a use."""
        _require_code_shape(code)
        affected: list[UUID] = [user_id]
        async with self._uow.begin():
            user = await self._users.get_for_update(user_id)
            if user is None or user.status is not UserStatus.ACTIVE:
                raise DomainError(ErrorCode.UNAUTHENTICATED, "Authentication required.")
            # Before the verification check: a child without a mailbox is never verified.
            if await self._players.is_child_login(user_id):
                raise DomainError(
                    ErrorCode.CHILD_CANNOT_REDEEM, "Ask your parent to use this link."
                )
            if not user.is_email_verified:
                raise DomainError(ErrorCode.EMAIL_NOT_VERIFIED, "Verify your email first.")
            link = await self._lock_link(code)
            match (user.role, link.kind):
                case (Role.PLAYER, ShareLinkKind.PLAYER_STATIC):
                    profiles = await self._profiles_to_link(user, player_profile_ids)
                    linked = [p.id for p in profiles if await self._link_profile(link, p.id)]
                    affected += [p.login_user_id for p in profiles if p.login_user_id]
                    changed = bool(linked)
                case (Role.COACH, ShareLinkKind.COACH_UNIQUE):
                    if player_profile_ids:
                        raise DomainError(
                            ErrorCode.VALIDATION_ERROR, "Coaches cannot link player profiles."
                        )
                    _require_target(link, user.email)
                    linked = []
                    changed = await self._join_as_coach(link, user.id)
                case _:
                    raise DomainError(
                        ErrorCode.WRONG_LINK_KIND, "This link is for a different account type."
                    )
            if changed:
                await self._record_redemption(link, user.id, ctx, act_user_id=act_user_id)
        if changed:
            for affected_id in affected:
                await invalidate_after_commit(
                    self._cache.invalidate(affected_id), user_count=1, trainer_id=link.trainer_id
                )
        return Redemption(link.trainer_id, linked, not changed)

    async def _create_account(
        self, code: str, account: NewAccount, password_hash: str, ctx: RequestContext
    ) -> AuthResult:
        link = await self._lock_link(code)
        coach = link.kind is ShareLinkKind.COACH_UNIQUE
        if coach:
            _require_target(link, account.email)  # before the lookup: no account oracle
        if await self._users.find_by_email(account.email) is not None:
            raise _account_exists()
        if account.player_profile_ids:
            raise _not_found()  # a new account owns no dependents yet
        now = self._clock.now()
        # Server defaults are set here too: reading an unloaded one would need implicit async IO.
        user = User(
            id=uuid7(),
            email=account.email,
            password_hash=password_hash,
            role=Role.COACH if coach else Role.PLAYER,
            status=UserStatus.ACTIVE,
            is_email_verified=False,
            must_change_password=False,
            last_login_at=now,
        )
        await self._users.add(
            user,
            Profile(
                user_id=user.id,
                first_name=account.first_name,
                last_name=account.last_name,
                phone=account.phone,
                timezone=account.timezone,
            ),
        )
        if coach:
            await self._join_as_coach(link, user.id)
        else:
            own = await self._new_own_profile(
                user.id, f"{account.first_name} {account.last_name}"
            )
            await self._link_profile(link, own.id)
        await self._record_redemption(link, user.id, ctx)
        await self._issuer.issue(
            user.id,
            OneTimeTokenPurpose.EMAIL_VERIFY,
            self._verify_ttl,
            JobName.SEND_VERIFICATION_EMAIL,
        )
        self._queue.enqueue_after_commit(
            JobName.SEND_WELCOME_EMAIL,
            job_id=f"{JobName.SEND_WELCOME_EMAIL.value}:{user.id}",
            user_id=str(user.id),
        )
        tokens = await self._sessions.issue_pair(user, trainer_id=link.trainer_id, ctx=ctx)
        return AuthResult(user, tokens)

    async def _lock_link(self, code: str) -> ShareLink:
        """Trainer row first (TASK-002 R-02), then the link row."""
        trainer_id = await self._links.find_trainer_id(code)
        if trainer_id is None or not await self._users.lock_active_trainer_for_share(trainer_id):
            raise _invalid_link()
        link = await self._links.lock_redeemable(code, now=self._clock.now())
        if link is None:
            raise _invalid_link()
        return link

    async def _profiles_to_link(
        self, user: User, player_profile_ids: Sequence[UUID]
    ) -> list[PlayerProfile]:
        """The own profile always: links on dependents alone give no tenant context (P2-D11)."""
        own = await self._players.own_profile(user.id)
        if own is None:
            profile = await self._users.get_profile(user.id)
            if profile is None:
                raise _not_found()
            own = await self._new_own_profile(
                user.id, f"{profile.first_name} {profile.last_name}"
            )
        profiles = [own]
        for player_id in dict.fromkeys(player_profile_ids):
            dependent = await self._players.get_owned_dependent(
                user.id, player_id, for_update=True
            )
            if dependent is None:
                raise _not_found()
            profiles.append(dependent)
        return profiles

    async def _new_own_profile(self, user_id: UUID, display_name: str) -> PlayerProfile:
        profile = PlayerProfile(
            id=uuid7(),
            owner_user_id=user_id,
            display_name=display_name[:100],  # column width; first + last can reach 201
            is_dependent=False,
        )
        self._players.add(profile)
        await self._players.flush()
        return profile

    async def _link_profile(self, share_link: ShareLink, player_id: UUID) -> bool:
        """True when a link was created or reactivated."""
        now = self._clock.now()
        link = await self._players.get_link(share_link.trainer_id, player_id, for_update=True)
        if link is None:
            self._players.add_link(
                TrainerPlayerLink(
                    id=uuid7(),
                    trainer_id=share_link.trainer_id,
                    player_profile_id=player_id,
                    source=LinkSource.SHARE_LINK,
                    share_link_id=share_link.id,
                    linked_at=now,
                    status=LinkStatus.ACTIVE,
                )
            )
            return True
        if link.status is LinkStatus.ACTIVE:
            return False
        link.status = LinkStatus.ACTIVE
        link.source = LinkSource.SHARE_LINK
        link.share_link_id = share_link.id
        link.linked_at = now
        return True

    async def _join_as_coach(self, link: ShareLink, user_id: UUID) -> bool:
        """False when already this trainer's coach. No automatic move between trainers (P2-D3)."""
        current = await self._coaches.get_active_by_user(user_id, for_update=True)
        if current is not None:
            if current.trainer_id == link.trainer_id:
                return False
            raise DomainError(
                ErrorCode.COACH_ALREADY_ASSIGNED, "Coach is already active under a trainer."
            )
        self._coaches.add(CoachProfile(id=uuid7(), user_id=user_id, trainer_id=link.trainer_id))
        return True

    async def _record_redemption(
        self,
        link: ShareLink,
        user_id: UUID,
        ctx: RequestContext,
        *,
        act_user_id: UUID | None = None,
    ) -> None:
        now = self._clock.now()
        if not await self._links.claim_use(link.id, now=now):
            raise _invalid_link()
        self._links.add_event(
            ShareLinkEvent(
                id=uuid7(),
                share_link_id=link.id,
                kind=ShareLinkEventKind.REGISTERED,
                occurred_at=now,
                ua_hash=ctx.ua_hash,
                ip_hash=ctx.ip_hash,
            )
        )
        # Events carry no user id, so the audit row is the only trace of who redeemed.
        self._audit.record(
            _AUDIT_REDEEMED,
            actor_user_id=user_id,
            act_user_id=act_user_id,
            target_type="share_link",
            target_id=link.id,
            metadata={"trainer_id": str(link.trainer_id)},
            ctx=ctx,
        )


def _require_code_shape(code: str) -> None:
    if not is_code_shaped(code):
        raise _invalid_link()


def _require_target(link: ShareLink, email: str) -> None:
    if (link.target_email or "").casefold() != email.casefold():
        raise DomainError(ErrorCode.LINK_EMAIL_MISMATCH, "This invitation is for another email.")


def _account_exists() -> DomainError:
    return DomainError(
        ErrorCode.ACCOUNT_EXISTS,
        "An account with this email exists. Sign in, then open the link again.",
        details={"action": "login_then_redeem"},
    )


def _invalid_link() -> DomainError:
    return DomainError(ErrorCode.SHARE_LINK_INVALID, "This link is not valid.")


def _not_found() -> DomainError:
    return DomainError(ErrorCode.NOT_FOUND, "Not found.")
```

`src/services/factory.py` (import `RegistrationService`):

```python
    def registration(self) -> RegistrationService:
        return RegistrationService(
            uow=self._uow(),
            queue=self._queue,
            users=UserRepository(self._session),
            links=ShareLinkRepository(self._session),
            players=PlayerRepository(self._session),
            coaches=CoachRepository(self._session),
            sessions=self._session_service(),
            hasher=self._deps.hasher,
            issuer=self._issuer(),
            audit=self._audit(),
            principal_cache=self._cache(),
            clock=self._deps.clock,
            verify_ttl=timedelta(hours=self._deps.settings.email_verify_ttl_hours),
        )
```

**Step 5:** `uv run ruff format . && uv run ruff check --fix . && uv run pytest tests/integration/test_registration_service.py tests/integration/test_share_link_service.py tests/e2e/test_share_links.py -q && uv run mypy src tests`. Expected: PASS.

**Step 6: Commit**

```bash
git add src/services src/repositories tests/integration/test_registration_service.py
git commit -m "feat(share-links): redemption for new and existing accounts (TASK-001 P2)"
```

#### Task 21.3: Route, schemas, optional principal

**Files:**
- Modify: `src/api/deps.py`, `src/api/providers.py`, `src/api/v1/auth/schemas.py`, `src/api/v1/auth/routes.py`
- Test: `tests/e2e/test_register.py`

**Step 1: Write the failing tests**

```python
from http import HTTPStatus

from httpx import AsyncClient
from pytest import fixture, mark
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.security import PasswordHasher
from src.models.identity import User
from src.models.profiles import ShareLink
from tests.conftest import STRONG_PASSWORD
from tests.e2e.conftest import bearer, login
from tests.helpers import create_share_link, create_trainer, create_user

pytestmark = mark.integration

_URL = "/api/v1/auth/register"
_ACCOUNT = {
    "email": "new@example.com",
    "password": STRONG_PASSWORD,
    "first_name": "Nina",
    "last_name": "Player",
    "timezone": "Europe/Minsk",
}


@fixture
async def trainer(db_session: AsyncSession, hasher: PasswordHasher) -> User:
    return await create_trainer(db_session, hasher)


@fixture
async def link(db_session: AsyncSession, trainer: User) -> ShareLink:
    return await create_share_link(db_session, trainer)


async def test__register__anonymous_gets_201_and_a_working_token_for_the_trainer(
    client: AsyncClient, trainer: User, link: ShareLink
) -> None:
    response = await client.post(_URL, params={"share_code": link.code}, json=_ACCOUNT)

    body = response.json()
    me = await client.get("/api/v1/me", headers=bearer(body["access_token"]))
    assert response.status_code == HTTPStatus.CREATED, response.text
    assert (body["trainer_id"], body["user"]["role"]) == (str(trainer.id), "player")
    assert me.status_code == HTTPStatus.OK


async def test__register__signed_in_player_gets_200_without_a_body(
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    trainer: User,
    link: ShareLink,
) -> None:
    await create_user(db_session, hasher, email_verified=True)
    tokens = await login(client, "player@example.com")

    response = await client.post(
        _URL, params={"share_code": link.code}, headers=bearer(tokens["access_token"])
    )

    body = response.json()
    assert response.status_code == HTTPStatus.OK, response.text
    assert (body["trainer_id"], body["already_linked"]) == (str(trainer.id), False)
    assert len(body["linked_player_profile_ids"]) == 1


async def test__register__existing_email_is_409_with_the_next_action(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, link: ShareLink
) -> None:
    await create_user(db_session, hasher, email=_ACCOUNT["email"])

    response = await client.post(_URL, params={"share_code": link.code}, json=_ACCOUNT)

    body = response.json()
    assert response.status_code == HTTPStatus.CONFLICT
    assert (body["error_code"], body["details"]) == (
        "ACCOUNT_EXISTS",
        {"action": "login_then_redeem"},
    )


@mark.parametrize(
    "payload",
    [
        None,
        {"email": "new@example.com"},
        {**_ACCOUNT, "role": "trainer"},
        {**_ACCOUNT, "timezone": "Mars/Olympus"},
        {**_ACCOUNT, "player_profile_ids": []},
    ],
)
async def test__register__invalid_anonymous_body_is_422(
    client: AsyncClient, link: ShareLink, payload: dict[str, object] | None
) -> None:
    response = await client.post(_URL, params={"share_code": link.code}, json=payload)

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert response.json()["error_code"] == "VALIDATION_ERROR"


async def test__register__signed_in_caller_may_not_send_account_fields(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, link: ShareLink
) -> None:
    await create_user(db_session, hasher, email_verified=True)
    tokens = await login(client, "player@example.com")

    response = await client.post(
        _URL,
        params={"share_code": link.code},
        json=_ACCOUNT,
        headers=bearer(tokens["access_token"]),
    )

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY


@mark.parametrize("authorization", ["Bearer not-a-token", "Basic abc", ""])
async def test__register__bad_credentials_never_fall_back_to_anonymous(
    client: AsyncClient, link: ShareLink, authorization: str
) -> None:
    response = await client.post(
        _URL,
        params={"share_code": link.code},
        json=_ACCOUNT,
        headers={"Authorization": authorization},
    )

    assert response.status_code == HTTPStatus.UNAUTHORIZED


@mark.parametrize(
    ("params", "status", "error_code"),
    [
        ({}, HTTPStatus.UNPROCESSABLE_ENTITY, "VALIDATION_ERROR"),
        ({"share_code": "a" * 40}, HTTPStatus.NOT_FOUND, "SHARE_LINK_INVALID"),
        (
            {"camp_submission_id": "00000000-0000-0000-0000-000000000001"},
            HTTPStatus.BAD_GATEWAY,
            "NOT_AVAILABLE",
        ),
    ],
)
async def test__register__query_rules(
    client: AsyncClient, params: dict[str, str], status: HTTPStatus, error_code: str
) -> None:
    response = await client.post(_URL, params=params, json=_ACCOUNT)

    assert (response.status_code, response.json()["error_code"]) == (status, error_code)
```

**Step 2:** `uv run pytest tests/e2e/test_register.py -q`. Expected: FAIL (404/405 on the route).

**Step 3: Implement**

`src/api/deps.py`, after `get_gated_principal`:

```python
async def get_optional_principal(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
    state: StateDep,
    session: SessionDep,
) -> Principal | None:
    """None only without an Authorization header: a bad one is 401, never anonymous."""
    if "authorization" not in request.headers:
        return None
    return await get_gated_principal(await get_principal(credentials, state, session))
```

`src/api/providers.py`:

```python
async def get_registration_service(builder: BuilderDep) -> RegistrationService:
    return builder.registration()
```

`src/api/v1/auth/schemas.py` (extend imports: `field_validator`; `Timezone`, `known_timezone` from common; `ErrorCode`, `DomainError`, `ErrorDetailData` from `src.core.errors`; `NewAccount`, `Redemption` from the service):

```python
_REQUIRED_FOR_NEW_ACCOUNT = ("email", "password", "first_name", "last_name", "timezone")


class RegisterRequest(StrictRequest):
    """One model for both callers; which fields are required depends on authentication."""

    email: EmailStr | None = None
    password: Password | None = None
    first_name: str | None = Field(default=None, min_length=1, max_length=100)
    last_name: str | None = Field(default=None, min_length=1, max_length=100)
    phone: str | None = Field(default=None, max_length=32)
    timezone: Timezone | None = None
    player_profile_ids: list[UUID] | None = Field(default=None, min_length=1, max_length=20)

    @field_validator("timezone")
    @classmethod
    def _check_timezone(cls, zone: str | None) -> str | None:
        return None if zone is None else known_timezone(zone)


class RegistrationResult(BaseModel):
    trainer_id: UUID
    linked_player_profile_ids: list[UUID]
    already_linked: bool


def to_new_account(body: RegisterRequest | None) -> NewAccount:
    request = body or RegisterRequest()
    if (
        request.email is None
        or request.password is None
        or request.first_name is None
        or request.last_name is None
        or request.timezone is None
    ):
        missing = [
            ErrorDetailData(name, "Field required", "missing")
            for name in _REQUIRED_FOR_NEW_ACCOUNT
            if getattr(request, name) is None
        ]
        raise DomainError(ErrorCode.VALIDATION_ERROR, "Request validation failed.", details=missing)
    return NewAccount(
        email=str(request.email),
        password=request.password,
        first_name=request.first_name,
        last_name=request.last_name,
        phone=request.phone,
        timezone=request.timezone,
        player_profile_ids=tuple(request.player_profile_ids or ()),
    )


def redeemable_profile_ids(body: RegisterRequest | None) -> list[UUID]:
    """A signed-in caller sends no account fields: ignoring a password silently would mislead."""
    if body is None:
        return []
    if body.model_fields_set - {"player_profile_ids"}:
        raise DomainError(
            ErrorCode.VALIDATION_ERROR, "Only player_profile_ids is allowed when signed in."
        )
    return body.player_profile_ids or []


def to_registration_result(redemption: Redemption) -> RegistrationResult:
    return RegistrationResult(
        trainer_id=redemption.trainer_id,
        linked_player_profile_ids=redemption.linked_player_profile_ids,
        already_linked=redemption.already_linked,
    )
```

`src/api/v1/auth/routes.py` (import `UUID`, `get_optional_principal`, `get_registration_service`, `RegistrationService` and the new schema names):

```python
@router.post(
    "/register",
    status_code=HTTPStatus.CREATED,
    response_model=AuthResponse | RegistrationResult,
    summary="Register or redeem a share link",
    operation_id="auth_register",
    description="Anonymous: creates an account (201). Signed in: adds the missing link (200).",
    dependencies=[Depends(register_rate_limit)],
    responses={
        HTTPStatus.OK.value: {"model": RegistrationResult},
        **error_responses(
            ErrorCode.UNAUTHENTICATED,
            ErrorCode.PASSWORD_CHANGE_REQUIRED,
            ErrorCode.CHILD_CANNOT_REDEEM,
            ErrorCode.EMAIL_NOT_VERIFIED,
            ErrorCode.LINK_EMAIL_MISMATCH,
            ErrorCode.NOT_FOUND,
            ErrorCode.SHARE_LINK_INVALID,
            ErrorCode.ACCOUNT_EXISTS,
            ErrorCode.WRONG_LINK_KIND,
            ErrorCode.COACH_ALREADY_ASSIGNED,
            ErrorCode.VALIDATION_ERROR,
            ErrorCode.WEAK_PASSWORD,
            ErrorCode.RATE_LIMITED,
            ErrorCode.NOT_AVAILABLE,
        ),
    },
)
async def register(
    response: Response,
    ctx: RequestContextDep,
    service: Annotated[RegistrationService, Depends(get_registration_service)],
    principal: Annotated[Principal | None, Depends(get_optional_principal)],
    body: RegisterRequest | None = None,
    share_code: str | None = None,
    camp_submission_id: UUID | None = None,
) -> AuthResponse | RegistrationResult:
    if camp_submission_id is not None:
        raise DomainError(ErrorCode.NOT_AVAILABLE, "Camp registration is not available yet.")
    if share_code is None:
        raise DomainError(ErrorCode.VALIDATION_ERROR, "share_code is required.")
    if principal is None:
        result = await service.register(share_code, to_new_account(body), ctx)
        return to_auth_response(result.user, result.tokens)
    redemption = await service.redeem(
        share_code,
        user_id=principal.user_id,
        player_profile_ids=redeemable_profile_ids(body),
        ctx=ctx,
        act_user_id=principal.act,
    )
    response.status_code = HTTPStatus.OK
    return to_registration_result(redemption)
```

**Step 4:** `uv run ruff format . && uv run ruff check --fix . && uv run pytest -q && uv run mypy src tests`. Expected: PASS.

**Step 5: Commit**

```bash
git add src/api tests/e2e/test_register.py
git commit -m "feat(auth): POST /auth/register with share-link redemption (TASK-001 P2)"
```

---

### Task 22: Concurrency tests for redemption

**Files:**
- Create: `tests/integration/test_registration_races.py`

These use real commits (savepoint sessions cannot interleave), one `AsyncSession` and one job queue per caller (`discard()` on a shared queue would drop another caller's jobs), and `clean_committed_data`.

**Step 1: Write the tests**

```python
"""Share-link redemption under contention, on real committed transactions."""

from asyncio import Semaphore, create_task, gather, sleep, wait_for
from collections import Counter
from datetime import timedelta
from uuid import UUID

from pytest import mark
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from src.core.errors import DomainError, ErrorCode
from src.core.security import PasswordHasher
from src.models.enums import ShareLinkKind, UserStatus
from src.models.identity import User
from src.models.profiles import CoachProfile, ShareLink, TrainerPlayerLink
from src.repositories.users import UserRepository
from src.services.factory import ServiceBuilder, ServiceDeps
from src.services.registration import NewAccount
from tests.conftest import START, STRONG_PASSWORD
from tests.fakes.queue import InMemoryJobQueue
from tests.helpers import create_share_link, create_trainer, create_user, make_ctx

pytestmark = mark.integration

# Below the pool limit (5 + 10 overflow): the pool must not be the thing under test.
_PARALLEL = 10
_EMAIL = "invitee@example.com"
_BLOCKED_SECONDS = 0.3
_TIMEOUT_SECONDS = 5


async def test__registration_race__single_use_coach_link_has_one_winner(
    migrated_engine: AsyncEngine,
    clean_committed_data: None,
    hasher: PasswordHasher,
    service_deps: ServiceDeps,
) -> None:
    _, link = await _committed_link(migrated_engine, hasher, ShareLinkKind.COACH_UNIQUE)

    outcomes = await _register_all(migrated_engine, service_deps, link.code, [_EMAIL] * 20)

    assert Counter(outcomes) == {None: 1, ErrorCode.SHARE_LINK_INVALID: 19}
    assert await _count(migrated_engine, CoachProfile) == 1
    assert await _use_count(migrated_engine, link.id) == 1


async def test__registration_race__static_link_loses_no_writes_over_200_signups(
    migrated_engine: AsyncEngine,
    clean_committed_data: None,
    hasher: PasswordHasher,
    service_deps: ServiceDeps,
) -> None:
    _, link = await _committed_link(migrated_engine, hasher, ShareLinkKind.PLAYER_STATIC)
    emails = [f"player{number}@example.com" for number in range(200)]

    outcomes = await _register_all(migrated_engine, service_deps, link.code, emails)

    assert Counter(outcomes) == {None: 200}
    assert await _count(migrated_engine, TrainerPlayerLink) == 200
    assert await _use_count(migrated_engine, link.id) == 200


async def test__registration_race__same_email_yields_one_account(
    migrated_engine: AsyncEngine,
    clean_committed_data: None,
    hasher: PasswordHasher,
    service_deps: ServiceDeps,
) -> None:
    _, link = await _committed_link(migrated_engine, hasher, ShareLinkKind.PLAYER_STATIC)

    outcomes = await _register_all(migrated_engine, service_deps, link.code, [_EMAIL] * 10)

    assert Counter(outcomes) == {None: 1, ErrorCode.ACCOUNT_EXISTS: 9}


async def test__registration_race__repeated_redeem_by_one_player_counts_once(
    migrated_engine: AsyncEngine,
    clean_committed_data: None,
    hasher: PasswordHasher,
    service_deps: ServiceDeps,
) -> None:
    _, link = await _committed_link(migrated_engine, hasher, ShareLinkKind.PLAYER_STATIC)
    async with AsyncSession(migrated_engine, expire_on_commit=False) as session:
        player = await create_user(session, hasher, email_verified=True)

    async def redeem() -> bool:
        async with AsyncSession(migrated_engine, expire_on_commit=False) as session:
            builder = ServiceBuilder(session=session, queue=InMemoryJobQueue(), deps=service_deps)
            result = await builder.registration().redeem(
                link.code, user_id=player.id, player_profile_ids=[], ctx=make_ctx()
            )
        return result.already_linked

    outcomes = await gather(*(redeem() for _ in range(_PARALLEL)))

    assert Counter(outcomes) == {False: 1, True: _PARALLEL - 1}
    assert await _use_count(migrated_engine, link.id) == 1


@mark.parametrize("target", ["trainer", "link"])
async def test__registration_race__waits_for_a_competing_deactivation_and_fails(
    migrated_engine: AsyncEngine,
    clean_committed_data: None,
    hasher: PasswordHasher,
    service_deps: ServiceDeps,
    target: str,
) -> None:
    trainer, link = await _committed_link(migrated_engine, hasher, ShareLinkKind.PLAYER_STATIC)
    async with AsyncSession(migrated_engine, expire_on_commit=False) as holder:
        async with holder.begin():
            if target == "trainer":
                locked = await UserRepository(holder).get_for_update(trainer.id)
                assert locked is not None
                locked.status = UserStatus.INACTIVE
            else:
                row = await holder.get(ShareLink, link.id)
                assert row is not None
                row.is_active = False
            await holder.flush()
            register = create_task(_register(migrated_engine, service_deps, link.code, _EMAIL))
            await sleep(_BLOCKED_SECONDS)
            assert not register.done()
        outcome = await wait_for(register, _TIMEOUT_SECONDS)

    assert outcome is ErrorCode.SHARE_LINK_INVALID


async def _committed_link(
    engine: AsyncEngine, hasher: PasswordHasher, kind: ShareLinkKind
) -> tuple[User, ShareLink]:
    coach = kind is ShareLinkKind.COACH_UNIQUE
    async with AsyncSession(engine, expire_on_commit=False) as session:
        trainer = await create_trainer(session, hasher)
        link = await create_share_link(
            session,
            trainer,
            kind=kind,
            target_email=_EMAIL if coach else None,
            expires_at=START + timedelta(days=7) if coach else None,
        )
    return trainer, link


async def _register(
    engine: AsyncEngine, deps: ServiceDeps, code: str, email: str
) -> ErrorCode | None:
    account = NewAccount(
        email=email,
        password=STRONG_PASSWORD,
        first_name="Nina",
        last_name="Player",
        phone=None,
        timezone="UTC",
    )
    async with AsyncSession(engine, expire_on_commit=False) as session:
        builder = ServiceBuilder(session=session, queue=InMemoryJobQueue(), deps=deps)
        try:
            await builder.registration().register(code, account, make_ctx())
        except DomainError as exc:
            return exc.code
    return None


async def _register_all(
    engine: AsyncEngine, deps: ServiceDeps, code: str, emails: list[str]
) -> list[ErrorCode | None]:
    gate = Semaphore(_PARALLEL)

    async def limited(email: str) -> ErrorCode | None:
        async with gate:
            return await _register(engine, deps, code, email)

    return await gather(*(limited(email) for email in emails))


async def _count(engine: AsyncEngine, model: type[CoachProfile | TrainerPlayerLink]) -> int:
    async with AsyncSession(engine) as session:
        return (await session.execute(select(func.count()).select_from(model))).scalar_one()


async def _use_count(engine: AsyncEngine, link_id: UUID) -> int:
    async with AsyncSession(engine) as session:
        statement = select(ShareLink.use_count).where(ShareLink.id == link_id)
        return (await session.execute(statement)).scalar_one()
```

**Step 2:** `uv run pytest tests/integration/test_registration_races.py -q`. Expected: PASS, with no new production code.

**Step 3: Prove the tests bite.** Temporarily remove `.with_for_update()` from `ShareLinkRepository.lock_redeemable` and run again. Expected: `test__registration_race__single_use_coach_link_has_one_winner` FAILS (the losers get `ACCOUNT_EXISTS` instead of `SHARE_LINK_INVALID`). The deactivation tests keep passing because `claim_use` re-checks the predicate. Restore the line; `git diff src` must be empty.

**Step 4: Commit**

```bash
uv run ruff format . && uv run ruff check --fix . && uv run mypy src tests
git add tests/integration/test_registration_races.py
git commit -m "test(share-links): concurrency coverage for redemption (TASK-001 P2)"
```

---

# Phase G: Profile extras, hardening, docs

### Task 23: Email change (`POST /me/email-change`, `POST /auth/email-change/confirm`)

Revised 2026-12-24 against merged code (`e5ff162`) and `specs/api-designer-spec.md`. Decisions P2-D20..D23.

**Already in the code, do not recreate:** `OneTimeTokenPurpose.EMAIL_CHANGE` (allowed by migration `0001`), `JobName.SEND_EMAIL_CHANGE`, `EmailTemplate.EMAIL_CHANGE` (there are no template files), `one_time_tokens.payload`, `OneTimeTokenIssuer.issue(..., payload=)`, `uq_users_email -> EMAIL_TAKEN` in `src/db/errors.py`, `PlayerRepository.is_child_login`, `forbid_impersonation`. No migration.

**Contract**

| Endpoint | Request | Success | Errors |
|:---|:---|:---|:---|
| `POST /me/email-change` (Bearer) | `{new_email, current_password}` | 202 `{"status":"accepted"}` | 401 `INVALID_CREDENTIALS`/`UNAUTHENTICATED`, 403 `PASSWORD_CHANGE_REQUIRED`/`IMPERSONATION_FORBIDDEN`/`CHILD_FORBIDDEN`, 422, 429 |
| `POST /auth/email-change/confirm` (public) | `{token}` | 204 | 400 `TOKEN_INVALID`, 409 `EMAIL_TAKEN`, 429 |

A taken target address is treated exactly like a free one at request time (token issued, mail sent, 202). The conflict appears only at confirm.

**Lock order (read before coding).** Confirm supersedes the user's open reset and verification tokens while it holds the `users` row lock. The merged `confirm_password_reset` and `verify_email` lock the token row first and the user second, which would deadlock against it. All three flows must lock **user, then token**: `find_open` (no lock), `get_for_update`, `consume`.

**Files**
- Create: `src/services/email_change.py`, `tests/integration/test_email_change_service.py`, `tests/integration/test_email_change_races.py`, `tests/e2e/test_email_change.py`
- Modify: `src/core/config.py`, `src/core/rate_limit.py`, `src/services/{auth,factory}.py`, `src/api/providers.py`, `src/api/v1/me/{routes,schemas}.py`, `src/api/v1/auth/{routes,schemas}.py`, `src/jobs/{identity_jobs,worker}.py`
- Test: extend `tests/integration/test_identity_jobs.py`

#### Task 23.1: Request and confirm service

**Step 1: Write the failing tests**

```python
# tests/integration/test_email_change_service.py
from datetime import timedelta

from pytest import mark, raises
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.config import Settings
from src.core.errors import DomainError, ErrorCode
from src.core.ports import JobName
from src.core.security import PasswordHasher
from src.models.identity import OneTimeToken, User
from src.services.factory import ServiceBuilder
from tests.conftest import STRONG_PASSWORD
from tests.fakes.clock import FrozenClock
from tests.fakes.queue import InMemoryJobQueue
from tests.helpers import (
    create_player_profile,
    create_user,
    make_ctx,
    read,
    reveal_token,
    text_columns_containing,
)

pytestmark = mark.integration

_OLD = "old@example.com"
_NEW = "new@example.com"


async def test__email_change__request_with_wrong_password_is_invalid_credentials(
    builder: ServiceBuilder,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    job_queue: InMemoryJobQueue,
) -> None:
    user = await create_user(db_session, hasher, email=_OLD)

    with raises(DomainError) as raised:
        await _request(builder, user, password="wrong-password-000")

    assert raised.value.code is ErrorCode.INVALID_CREDENTIALS
    assert job_queue.sent == []


async def test__email_change__request_stores_payload_and_queues_the_job(
    builder: ServiceBuilder,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    job_queue: InMemoryJobQueue,
) -> None:
    user = await create_user(db_session, hasher, email=_OLD)

    await _request(builder, user)

    async def payloads(session: AsyncSession) -> list[dict[str, str] | None]:
        return list((await session.execute(select(OneTimeToken.payload))).scalars())

    assert await read(db_session, payloads) == [{"new_email": _NEW}]
    assert [item.job for item in job_queue.sent] == [JobName.SEND_EMAIL_CHANGE]
    # The address is nowhere else: not in audit_log, not yet on the user.
    assert await text_columns_containing(db_session, _NEW) == ["one_time_tokens.payload"]


async def test__email_change__taken_address_is_accepted_and_fails_only_at_confirm(
    builder: ServiceBuilder,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    job_queue: InMemoryJobQueue,
    settings: Settings,
) -> None:
    user = await create_user(db_session, hasher, email=_OLD)
    await create_user(db_session, hasher, email=_NEW)
    await _request(builder, user)
    token = await reveal_token(db_session, settings, job_queue, JobName.SEND_EMAIL_CHANGE)

    with raises(DomainError) as raised:
        await builder.email_change().confirm(token, make_ctx())

    assert raised.value.code is ErrorCode.EMAIL_TAKEN


async def test__email_change__same_address_sends_nothing(
    builder: ServiceBuilder,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    job_queue: InMemoryJobQueue,
) -> None:
    user = await create_user(db_session, hasher, email=_OLD)

    await _request(builder, user, new_email=_OLD.upper())

    assert job_queue.sent == []


async def test__email_change__child_login_is_forbidden(
    builder: ServiceBuilder, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    parent = await create_user(db_session, hasher, email="parent@example.com")
    child = await create_user(db_session, hasher, email=_OLD)
    await create_player_profile(db_session, parent, is_dependent=True, login_user=child)

    with raises(DomainError) as raised:
        await _request(builder, child)

    assert raised.value.code is ErrorCode.CHILD_FORBIDDEN


async def test__email_change__fourth_request_in_an_hour_is_rate_limited(
    builder: ServiceBuilder, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    user = await create_user(db_session, hasher, email=_OLD)
    for _ in range(3):
        await _request(builder, user)

    with raises(DomainError) as raised:
        await _request(builder, user)

    assert raised.value.code is ErrorCode.RATE_LIMITED


@mark.parametrize("spoil", ["used", "expired"])
async def test__email_change__used_or_expired_token_is_token_invalid(
    spoil: str,
    builder: ServiceBuilder,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    job_queue: InMemoryJobQueue,
    settings: Settings,
    clock: FrozenClock,
) -> None:
    user = await create_user(db_session, hasher, email=_OLD)
    await _request(builder, user)
    token = await reveal_token(db_session, settings, job_queue, JobName.SEND_EMAIL_CHANGE)
    if spoil == "used":
        await builder.email_change().confirm(token, make_ctx())
    else:
        clock.advance(timedelta(hours=25))

    with raises(DomainError) as raised:
        await builder.email_change().confirm(token, make_ctx())

    assert raised.value.code is ErrorCode.TOKEN_INVALID


async def test__email_change__password_reset_token_is_token_invalid(
    builder: ServiceBuilder,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    job_queue: InMemoryJobQueue,
    settings: Settings,
) -> None:
    await create_user(db_session, hasher, email=_OLD)
    await builder.auth().request_password_reset(_OLD)
    token = await reveal_token(db_session, settings, job_queue, JobName.SEND_PASSWORD_RESET)

    with raises(DomainError) as raised:
        await builder.email_change().confirm(token, make_ctx())

    assert raised.value.code is ErrorCode.TOKEN_INVALID


async def test__email_change__confirm_kills_reset_links_sent_to_the_old_address(
    builder: ServiceBuilder,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    job_queue: InMemoryJobQueue,
    settings: Settings,
) -> None:
    user = await create_user(db_session, hasher, email=_OLD)
    await builder.auth().request_password_reset(_OLD)
    reset = await reveal_token(db_session, settings, job_queue, JobName.SEND_PASSWORD_RESET)
    await _request(builder, user)
    token = await reveal_token(db_session, settings, job_queue, JobName.SEND_EMAIL_CHANGE)
    await builder.email_change().confirm(token, make_ctx())

    with raises(DomainError) as raised:
        await builder.auth().confirm_password_reset(reset, "another-strong-passphrase-77")

    assert raised.value.code is ErrorCode.TOKEN_INVALID


async def test__email_change__password_change_cancels_the_pending_change(
    builder: ServiceBuilder,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    job_queue: InMemoryJobQueue,
    settings: Settings,
) -> None:
    user = await create_user(db_session, hasher, email=_OLD)
    await _request(builder, user)
    token = await reveal_token(db_session, settings, job_queue, JobName.SEND_EMAIL_CHANGE)
    await builder.auth().change_password(
        user_id=user.id,
        family_id=user.id,  # any id: there are no sessions to keep
        current_password=STRONG_PASSWORD,
        new_password="another-strong-passphrase-77",
    )

    with raises(DomainError) as raised:
        await builder.email_change().confirm(token, make_ctx())

    assert raised.value.code is ErrorCode.TOKEN_INVALID


async def _request(
    builder: ServiceBuilder,
    user: User,
    *,
    new_email: str = _NEW,
    password: str = STRONG_PASSWORD,
) -> None:
    await builder.email_change().request(
        user_id=user.id, new_email=new_email, current_password=password, ctx=make_ctx()
    )
```

**Step 2:** `uv run pytest tests/integration/test_email_change_service.py -q`. Expected: FAIL, `ServiceBuilder` has no attribute `email_change`.

**Step 3: Implement**

`src/core/config.py`, after `email_verify_ttl_hours`:

```python
    email_change_ttl_hours: int = 24
```

`src/core/rate_limit.py`, after `VERIFY_RESEND_PER_USER`:

```python
EMAIL_CHANGE_PER_USER = RateRule("email_change_user", 3, 3600)  # decision P2-D22
```

```python
# src/services/email_change.py
from datetime import timedelta
from uuid import UUID

from src.core.context import RequestContext
from src.core.errors import DomainError, ErrorCode
from src.core.ports import Clock, JobName
from src.core.rate_limit import EMAIL_CHANGE_PER_USER, LOGIN_PER_USER, RateLimiter
from src.core.security import PasswordHasher, hash_token
from src.db.session import UnitOfWork
from src.models.enums import OneTimeTokenPurpose, UserStatus
from src.repositories.one_time_tokens import OneTimeTokenRepository
from src.repositories.players import PlayerRepository
from src.repositories.refresh_tokens import RefreshTokenRepository
from src.repositories.users import UserRepository
from src.services.audit import AuditService
from src.services.principal_cache import PrincipalCache, invalidate_after_commit
from src.services.token_issuer import OneTimeTokenIssuer

# Links mailed to the old address must stop working once the address changes.
_OLD_ADDRESS_PURPOSES = (OneTimeTokenPurpose.PASSWORD_RESET, OneTimeTokenPurpose.EMAIL_VERIFY)


class EmailChangeService:
    """Owns transactions. Row lock order is always user, then one-time token."""

    def __init__(
        self,
        *,
        uow: UnitOfWork,
        users: UserRepository,
        players: PlayerRepository,
        refresh_tokens: RefreshTokenRepository,
        one_time_tokens: OneTimeTokenRepository,
        issuer: OneTimeTokenIssuer,
        audit: AuditService,
        hasher: PasswordHasher,
        limiter: RateLimiter,
        principal_cache: PrincipalCache,
        clock: Clock,
        ttl: timedelta,
    ) -> None:
        self._uow = uow
        self._users = users
        self._players = players
        self._refresh_tokens = refresh_tokens
        self._otts = one_time_tokens
        self._issuer = issuer
        self._audit = audit
        self._hasher = hasher
        self._limiter = limiter
        self._cache = principal_cache
        self._clock = clock
        self._ttl = ttl

    async def request(
        self, *, user_id: UUID, new_email: str, current_password: str, ctx: RequestContext
    ) -> None:
        """No uniqueness check on purpose: a taken address must look like a free one."""
        await self._limiter.check(LOGIN_PER_USER, str(user_id))
        async with self._uow.begin():
            user = await self._users.get_by_id(user_id)
            is_child = await self._players.is_child_login(user_id)
        verified_hash = user.password_hash if user else ""
        if user is None or not await self._hasher.verify(verified_hash, current_password):
            await self._limiter.hit(LOGIN_PER_USER, str(user_id))  # only wrong guesses count
            raise _invalid_credentials()
        if is_child:
            raise DomainError(ErrorCode.CHILD_FORBIDDEN, "Child accounts cannot do this.")
        await self._limiter.hit(EMAIL_CHANGE_PER_USER, str(user_id))  # each call mails a stranger
        async with self._uow.begin():
            locked = await self._users.get_for_update(user_id)
            if locked is None or locked.status is not UserStatus.ACTIVE:
                raise DomainError(ErrorCode.UNAUTHENTICATED, "Authentication required.")
            if locked.password_hash != verified_hash:
                raise _invalid_credentials()
            if locked.email.casefold() == new_email.casefold():
                return
            await self._issuer.issue(
                user_id,
                OneTimeTokenPurpose.EMAIL_CHANGE,
                self._ttl,
                JobName.SEND_EMAIL_CHANGE,
                payload={"new_email": new_email},
            )
            self._audit.record(
                "user.email_change_requested",
                actor_user_id=user_id,
                target_type="user",
                target_id=user_id,
                ctx=ctx,
            )

    async def confirm(self, token: str, ctx: RequestContext) -> None:
        token_hash = hash_token(token)
        async with self._uow.begin():
            now = self._clock.now()
            found = await self._otts.find_open(token_hash, OneTimeTokenPurpose.EMAIL_CHANGE, now)
            user = await self._users.get_for_update(found.user_id) if found else None
            if user is None or user.status is not UserStatus.ACTIVE:
                raise _token_invalid()
            ott = await self._otts.consume(token_hash, OneTimeTokenPurpose.EMAIL_CHANGE, now)
            if ott is None or ott.payload is None:
                raise _token_invalid()
            # uq_users_email decides the race; UnitOfWork turns it into EMAIL_TAKEN.
            user.email = ott.payload["new_email"]
            user.is_email_verified = True
            for purpose in _OLD_ADDRESS_PURPOSES:
                await self._otts.supersede_open(user.id, purpose, now)
            await self._refresh_tokens.revoke_user_families(user.id, now)
            self._audit.record(
                "user.email_changed",
                actor_user_id=user.id,
                target_type="user",
                target_id=user.id,
                ctx=ctx,
            )
        await invalidate_after_commit(self._cache.invalidate(user.id), user_count=1)


def _invalid_credentials() -> DomainError:
    return DomainError(ErrorCode.INVALID_CREDENTIALS, "Invalid credentials.")


def _token_invalid() -> DomainError:
    return DomainError(ErrorCode.TOKEN_INVALID, "Token is invalid or expired.")
```

`src/services/factory.py` (import `EmailChangeService`, add after `profile()`):

```python
    def email_change(self) -> EmailChangeService:
        deps = self._deps
        return EmailChangeService(
            uow=self._uow(),
            users=UserRepository(self._session),
            players=PlayerRepository(self._session),
            refresh_tokens=RefreshTokenRepository(self._session),
            one_time_tokens=OneTimeTokenRepository(self._session),
            issuer=self._issuer(),
            audit=self._audit(),
            hasher=deps.hasher,
            limiter=RateLimiter(deps.redis, deps.clock),
            principal_cache=self._cache(),
            clock=deps.clock,
            ttl=timedelta(hours=deps.settings.email_change_ttl_hours),
        )
```

`src/services/auth.py`, two additions so a password reset or change cancels a pending email change:

```python
# in confirm_password_reset, next to revoke_user_families:
            await self._otts.supersede_open(user.id, OneTimeTokenPurpose.EMAIL_CHANGE, now)

# in change_password, inside the second transaction, next to revoke_user_families:
            await self._otts.supersede_open(
                user_id, OneTimeTokenPurpose.EMAIL_CHANGE, self._clock.now()
            )
```

**Step 4:** `uv run pytest tests/integration/test_email_change_service.py -q`. Expected: PASS.

**Step 5: Commit**

```bash
git add src/core src/services tests/integration/test_email_change_service.py
git commit -m "feat(auth): add email change service (TASK-001 P2)"
```

#### Task 23.2: Lock order

**Step 1: Write the failing test.** It holds the user row, starts each confirm flow, and proves the flow has not locked the token row while it waits.

```python
# tests/integration/test_email_change_races.py
from asyncio import create_task, sleep, wait_for

from pytest import mark
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from src.core.config import Settings
from src.core.ports import JobName
from src.core.security import PasswordHasher
from src.models.identity import OneTimeToken
from src.repositories.users import UserRepository
from src.services.factory import ServiceBuilder, ServiceDeps
from tests.conftest import STRONG_PASSWORD
from tests.fakes.queue import InMemoryJobQueue
from tests.helpers import create_user, make_ctx, reveal_token, sent_ott_id

pytestmark = mark.integration

_BLOCKED_SECONDS = 0.3
_TIMEOUT_SECONDS = 5
_EMAIL = "player@example.com"
_JOBS = {
    "password_reset": JobName.SEND_PASSWORD_RESET,
    "verify_email": JobName.SEND_VERIFICATION_EMAIL,
    "email_change": JobName.SEND_EMAIL_CHANGE,
}


@mark.parametrize("flow", sorted(_JOBS))
async def test__confirm_flows__lock_the_user_before_the_token(
    flow: str,
    migrated_engine: AsyncEngine,
    clean_committed_data: None,
    hasher: PasswordHasher,
    service_deps: ServiceDeps,
    job_queue: InMemoryJobQueue,
    settings: Settings,
) -> None:
    async with (
        AsyncSession(migrated_engine, expire_on_commit=False) as session,
        AsyncSession(migrated_engine, expire_on_commit=False) as holder,
        AsyncSession(migrated_engine, expire_on_commit=False) as probe,
    ):
        user = await create_user(session, hasher, email=_EMAIL)
        builder = ServiceBuilder(session=session, queue=job_queue, deps=service_deps)
        if flow == "password_reset":
            await builder.auth().request_password_reset(_EMAIL)
        elif flow == "verify_email":
            await builder.auth().resend_verification(user.id)
        else:
            await builder.email_change().request(
                user_id=user.id,
                new_email="new@example.com",
                current_password=STRONG_PASSWORD,
                ctx=make_ctx(),
            )
        token = await reveal_token(session, settings, job_queue, _JOBS[flow])
        ott_id = await sent_ott_id(job_queue, _JOBS[flow])
        confirms = {
            "password_reset": lambda: builder.auth().confirm_password_reset(
                token, "another-strong-passphrase-77"
            ),
            "verify_email": lambda: builder.auth().verify_email(token),
            "email_change": lambda: builder.email_change().confirm(token, make_ctx()),
        }

        async with holder.begin():
            assert await UserRepository(holder).get_for_update(user.id) is not None
            confirm = create_task(confirms[flow]())
            await sleep(_BLOCKED_SECONDS)
            assert not confirm.done()
            async with probe.begin():  # raises LockNotAvailable if the token row is held
                await probe.execute(
                    select(OneTimeToken.id)
                    .where(OneTimeToken.id == ott_id)
                    .with_for_update(nowait=True)
                )
        await wait_for(confirm, _TIMEOUT_SECONDS)
```

**Step 2:** `uv run pytest tests/integration/test_email_change_races.py -q`. Expected: `email_change` passes, the other two FAIL on the `nowait` lock.

**Step 3: Implement** in `src/services/auth.py`. Add the private method and use it in both flows.

```python
    async def _consume_locking_owner(self, token: str, purpose: OneTimeTokenPurpose) -> User:
        """Lock order user -> token, shared with email change. Call inside a transaction."""
        now = self._clock.now()
        token_hash = hash_token(token)
        found = await self._otts.find_open(token_hash, purpose, now)
        user = await self._users.get_for_update(found.user_id) if found else None
        if user is None or user.status is not UserStatus.ACTIVE:
            raise _token_invalid()
        if await self._otts.consume(token_hash, purpose, now) is None:
            raise _token_invalid()
        return user
```

```python
    async def confirm_password_reset(self, token: str, new_password: str) -> None:
        new_hash = await self._prepare_password(
            token, OneTimeTokenPurpose.PASSWORD_RESET, new_password
        )
        async with self._uow.begin():
            user = await self._consume_locking_owner(token, OneTimeTokenPurpose.PASSWORD_RESET)
            now = self._clock.now()
            user.password_hash = new_hash
            user.must_change_password = False
            await self._otts.supersede_open(user.id, OneTimeTokenPurpose.EMAIL_CHANGE, now)
            await self._refresh_tokens.revoke_user_families(user.id, now)
            self._audit.record(
                "user.password_reset", actor_user_id=user.id, target_type="user", target_id=user.id
            )
        await self._cache.invalidate(user.id)

    async def verify_email(self, token: str) -> None:
        async with self._uow.begin():
            user = await self._consume_locking_owner(token, OneTimeTokenPurpose.EMAIL_VERIFY)
            user.is_email_verified = True
        await self._cache.invalidate(user.id)
```

`setup` stays as it is: email change never touches `TRAINER_SETUP` tokens.

**Step 4:** `uv run pytest tests/integration tests/e2e/test_auth_token_routes.py -q`. Expected: PASS.

**Step 5: Commit**

```bash
git add src/services/auth.py tests/integration/test_email_change_races.py
git commit -m "fix(auth): lock the user before the one-time token on confirm (TASK-001 P2)"
```

#### Task 23.3: Mail job

**Step 1: Failing test**, appended to `tests/integration/test_identity_jobs.py` (import `send_email_change`). The file's `_seed` helper creates `player@example.com`; set the payload on the seeded row.

```python
async def test__send_email_change__mails_the_new_address_not_the_current_one(
    db_session: AsyncSession,
    session_factory_for_jobs: SessionFactory,
    hasher: PasswordHasher,
    settings: Settings,
    clock: FrozenClock,
) -> None:
    ott_id, _ = await _seed(db_session, hasher, clock, OneTimeTokenPurpose.EMAIL_CHANGE)
    async with db_session.begin():
        row = await db_session.get(OneTimeToken, UUID(ott_id))
        assert row is not None
        row.payload = {"new_email": "new@example.com"}
    sender = RecordingEmailSender()

    await send_email_change(
        _ctx(session_factory_for_jobs, sender, settings, clock), ott_id=ott_id
    )

    assert [(mail.to, mail.template, mail.link) for mail in sender.sent] == [
        (
            "new@example.com",
            EmailTemplate.EMAIL_CHANGE,
            f"{settings.frontend_base_url}/confirm-email-change?token=raw-token",
        )
    ]
```

**Step 2:** Run that file. Expected: ImportError.

**Step 3: Implement.** In `src/jobs/identity_jobs.py`:

```python
async def send_email_change(ctx: Mapping[str, Any], *, ott_id: str) -> None:
    await _send(
        ctx,
        ott_id,
        OneTimeTokenPurpose.EMAIL_CHANGE,
        EmailTemplate.EMAIL_CHANGE,
        "confirm-email-change",
    )
```

In `_send`, replace the line `recipient = user.email if user is not None else None` with:

```python
            if purpose is OneTimeTokenPurpose.EMAIL_CHANGE:
                recipient = (row.payload or {}).get("new_email")
            else:
                recipient = user.email if user is not None else None
```

In `src/jobs/worker.py`, import `send_email_change` and add it to `WorkerSettings.functions` (`tests/unit/test_worker_settings.py` fails without it).

**Step 4:** `uv run pytest tests/integration/test_identity_jobs.py tests/unit/test_worker_settings.py -q`. Expected: PASS.

**Step 5: Commit**

```bash
git add src/jobs tests/integration/test_identity_jobs.py
git commit -m "feat(jobs): send the email change confirmation to the new address (TASK-001 P2)"
```

#### Task 23.4: Routes

**Step 1: Failing test**

```python
# tests/e2e/test_email_change.py
from http import HTTPStatus

from httpx import AsyncClient
from pytest import mark
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.config import Settings
from src.core.ports import JobName
from src.core.security import PasswordHasher
from tests.conftest import STRONG_PASSWORD
from tests.e2e.conftest import bearer, login
from tests.fakes.queue import InMemoryJobQueue
from tests.helpers import create_user, reveal_token

pytestmark = mark.integration


async def test__email_change__new_address_logs_in_and_old_sessions_are_revoked(
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    job_queue: InMemoryJobQueue,
    settings: Settings,
) -> None:
    await create_user(db_session, hasher, email="old@example.com")
    session = await login(client, "old@example.com")

    requested = await client.post(
        "/api/v1/me/email-change",
        json={"new_email": "new@example.com", "current_password": STRONG_PASSWORD},
        headers=bearer(session["access_token"]),
    )
    token = await reveal_token(db_session, settings, job_queue, JobName.SEND_EMAIL_CHANGE)
    confirmed = await client.post("/api/v1/auth/email-change/confirm", json={"token": token})

    assert (requested.status_code, requested.json()) == (HTTPStatus.ACCEPTED, {"status": "accepted"})
    assert confirmed.status_code == HTTPStatus.NO_CONTENT
    refreshed = await client.post(
        "/api/v1/auth/refresh", json={"refresh_token": session["refresh_token"]}
    )
    assert refreshed.status_code == HTTPStatus.UNAUTHORIZED
    old = await client.post(
        "/api/v1/auth/login",
        json={"identifier": "old@example.com", "password": STRONG_PASSWORD},
    )
    assert old.status_code == HTTPStatus.UNAUTHORIZED
    assert (await login(client, "new@example.com"))["access_token"]
```

Also add an impersonation case: start impersonation as in `tests/e2e/test_r01_super_admin_forbidden.py`, call `POST /me/email-change` with that token, expect 403 `IMPERSONATION_FORBIDDEN`.

**Step 2:** Run. Expected: FAIL with 404.

**Step 3: Implement**

`src/api/v1/me/schemas.py` (import `EmailStr`):

```python
class EmailChangeRequest(StrictRequest):
    new_email: EmailStr
    current_password: str = Field(min_length=1, max_length=128)
```

`src/api/v1/auth/schemas.py`:

```python
class EmailChangeConfirm(StrictRequest):
    token: str = _TOKEN
```

`src/api/providers.py`:

```python
async def get_email_change_service(builder: BuilderDep) -> EmailChangeService:
    return builder.email_change()
```

`src/api/v1/me/routes.py` (import `RequestContextDep`, `forbid_impersonation`, `AcceptedResponse`, the provider, the service and schema):

```python
@router.post(
    "/email-change",
    status_code=HTTPStatus.ACCEPTED,
    response_model=AcceptedResponse,
    summary="Request an email change",
    operation_id="me_email_change",
    dependencies=[Depends(forbid_impersonation)],
    responses=error_responses(
        ErrorCode.UNAUTHENTICATED,
        ErrorCode.INVALID_CREDENTIALS,
        ErrorCode.PASSWORD_CHANGE_REQUIRED,
        ErrorCode.IMPERSONATION_FORBIDDEN,
        ErrorCode.CHILD_FORBIDDEN,
        ErrorCode.VALIDATION_ERROR,
        ErrorCode.RATE_LIMITED,
    ),
)
async def request_email_change(
    body: EmailChangeRequest,
    principal: Annotated[Principal, Depends(get_gated_principal)],
    ctx: RequestContextDep,
    service: Annotated[EmailChangeService, Depends(get_email_change_service)],
) -> AcceptedResponse:
    await service.request(
        user_id=principal.user_id,
        new_email=str(body.new_email),
        current_password=body.current_password,
        ctx=ctx,
    )
    return AcceptedResponse()
```

`src/api/v1/auth/routes.py`, after `verify_email`:

```python
@router.post(
    "/email-change/confirm",
    status_code=HTTPStatus.NO_CONTENT,
    response_class=Response,
    summary="Confirm an email change",
    operation_id="auth_email_change_confirm",
    dependencies=[Depends(ip_rate_limit)],
    responses=error_responses(
        ErrorCode.TOKEN_INVALID, ErrorCode.EMAIL_TAKEN, ErrorCode.RATE_LIMITED
    ),
)
async def confirm_email_change(
    body: EmailChangeConfirm,
    ctx: RequestContextDep,
    service: Annotated[EmailChangeService, Depends(get_email_change_service)],
) -> Response:
    await service.confirm(body.token, ctx)
    return Response(status_code=HTTPStatus.NO_CONTENT)
```

**Step 4:** `uv run ruff format . && uv run ruff check . && uv run mypy src tests && uv run pytest -q`. Expected: PASS.

**Step 5: Commit**

```bash
git add src/api tests/e2e/test_email_change.py
git commit -m "feat(me): email change endpoints (TASK-001 P2)"
```

---

### Task 24: Avatar upload (`POST /me/avatar/upload-url`, `POST /me/avatar/confirm`) and `avatar_url`

Revised 2026-12-24. Decisions P2-D5, D24, D25.

**Already in the code, do not recreate:** `profiles.avatar_key` (migration `0001` and model; **no migration**), `ObjectStorage` port (`presign_upload`, `describe`, `scan`, `delete`, `url_for`), `UnconfiguredObjectStorage`, `InMemoryObjectStorage` (`put`, `infected`, `deleted`), `ErrorCode.UPLOAD_REJECTED` (**no `FILE_*` codes**), erasure clearing `avatar_key`. Where the spec says `ObjectStorage.confirm`, the port's `describe` + `scan` do that job.

**Contract**

| Endpoint | Request | Success | Errors |
|:---|:---|:---|:---|
| `POST /me/avatar/upload-url` | `{content_type, size_bytes}` | 200 `{upload_url, object_key, required_headers, expires_at}` | 401, 403 `PASSWORD_CHANGE_REQUIRED`, 422 (bad type, size over 5 242 880), 502 `NOT_AVAILABLE` |
| `POST /me/avatar/confirm` | `{object_key}` | 200 `ProfileResponse` (not `MeResponse`) | 401, 403, 404 `NOT_FOUND`, 422 `UPLOAD_REJECTED`, 502 |

**Files**
- Create: `src/services/avatars.py`, `tests/integration/test_avatar_service.py`, `tests/e2e/test_avatar.py`
- Modify: `src/core/ports.py`, `src/repositories/users.py`, `src/services/{profile,factory}.py`, `src/api/providers.py`, `src/api/v1/me/{routes,schemas}.py`

#### Task 24.1: `AvatarService`

**Step 1: Write the failing tests**

```python
# tests/integration/test_avatar_service.py
from datetime import timedelta
from re import fullmatch
from uuid import UUID

from pytest import mark, raises
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.errors import DomainError, ErrorCode
from src.core.security import PasswordHasher
from src.models.identity import User
from src.services.factory import ServiceBuilder
from tests.fakes.clock import FrozenClock
from tests.fakes.storage import InMemoryObjectStorage
from tests.helpers import create_user

pytestmark = mark.integration

_PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 100
_JPEG = b"\xff\xd8\xff" + b"0" * 100
_WEBP = b"RIFF\x00\x00\x00\x00WEBP" + b"0" * 100
_MAX_BYTES = 5 * 1024 * 1024


@mark.parametrize(
    ("content_type", "extension"),
    [("image/png", "png"), ("image/jpeg", "jpg"), ("image/webp", "webp")],
)
async def test__avatar__upload_url_issues_a_key_under_the_caller(
    content_type: str,
    extension: str,
    builder: ServiceBuilder,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    clock: FrozenClock,
) -> None:
    user = await create_user(db_session, hasher)

    upload = await builder.avatars().upload_url(user.id, content_type, 100)

    assert fullmatch(rf"avatars/{user.id}/[0-9a-f]{{32}}\.{extension}", upload.object_key)
    assert upload.presigned.expires_at == clock.now() + timedelta(minutes=10)


@mark.parametrize(
    ("content_type", "data"),
    [("image/png", _PNG), ("image/jpeg", _JPEG), ("image/webp", _WEBP)],
)
async def test__avatar__confirm_saves_the_key(
    content_type: str,
    data: bytes,
    builder: ServiceBuilder,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    object_storage: InMemoryObjectStorage,
) -> None:
    user = await create_user(db_session, hasher)
    key = await _uploaded(builder, object_storage, user, data, content_type=content_type)

    profile = await builder.avatars().confirm(user.id, key)

    assert profile.avatar_key == key


async def test__avatar__replacing_deletes_the_previous_object(
    builder: ServiceBuilder,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    object_storage: InMemoryObjectStorage,
) -> None:
    user = await create_user(db_session, hasher)
    first = await _uploaded(builder, object_storage, user, _PNG)
    await builder.avatars().confirm(user.id, first)
    second = await _uploaded(builder, object_storage, user, _PNG)

    await builder.avatars().confirm(user.id, second)
    await builder.avatars().confirm(user.id, second)  # a retry must not delete the live object

    assert object_storage.deleted == [first]
    assert second in object_storage.objects


@mark.parametrize(
    "data",
    [_JPEG, b"not an image", b"RIFF\x00\x00\x00\x00WAVE", _PNG + b"0" * _MAX_BYTES],
    ids=["type_mismatch", "text", "riff_not_webp", "too_large"],
)
async def test__avatar__rejected_object_is_deleted(
    data: bytes,
    builder: ServiceBuilder,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    object_storage: InMemoryObjectStorage,
) -> None:
    user = await create_user(db_session, hasher)
    key = await _uploaded(builder, object_storage, user, data)

    with raises(DomainError) as raised:
        await builder.avatars().confirm(user.id, key)

    assert raised.value.code is ErrorCode.UPLOAD_REJECTED
    assert object_storage.deleted == [key]


async def test__avatar__infected_object_is_rejected(
    builder: ServiceBuilder,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    object_storage: InMemoryObjectStorage,
) -> None:
    user = await create_user(db_session, hasher)
    key = await _uploaded(builder, object_storage, user, _PNG)
    object_storage.infected.add(key)

    with raises(DomainError) as raised:
        await builder.avatars().confirm(user.id, key)

    assert raised.value.code is ErrorCode.UPLOAD_REJECTED


@mark.parametrize(
    "template",
    [
        "avatars/{other}/0123456789abcdef0123456789abcdef.png",
        "avatars/{own}/../{other}/0123456789abcdef0123456789abcdef.png",
        "avatars/{own}/0123456789abcdef0123456789abcdef.png",  # never uploaded
    ],
)
async def test__avatar__foreign_malformed_or_missing_key_is_not_found(
    template: str,
    builder: ServiceBuilder,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    object_storage: InMemoryObjectStorage,
) -> None:
    user = await create_user(db_session, hasher)
    other = await create_user(db_session, hasher, email="other@example.com")
    object_storage.put(template.format(own=other.id, other=other.id), _PNG)

    with raises(DomainError) as raised:
        await builder.avatars().confirm(user.id, template.format(own=user.id, other=other.id))

    assert raised.value.code is ErrorCode.NOT_FOUND
    assert object_storage.deleted == []


async def _uploaded(
    builder: ServiceBuilder,
    storage: InMemoryObjectStorage,
    user: User,
    data: bytes,
    *,
    content_type: str = "image/png",
) -> str:
    user_id: UUID = user.id
    upload = await builder.avatars().upload_url(user_id, content_type, 100)
    storage.put(upload.object_key, data)
    return upload.object_key
```

**Step 2:** Run. Expected: FAIL, no attribute `avatars`.

**Step 3: Implement**

`src/core/ports.py`, above `ObjectStorage`; also extend its docstring:

```python
class ObjectStorageError(Exception):
    """Raised by an ObjectStorage adapter when the store call failed and a retry may succeed."""
```

```python
class ObjectStorage(Protocol):
    """File bytes never pass through this API (api spec, content type).

    Adapter requirement: a presigned upload must not be able to overwrite an existing object
    (for example a signed `If-None-Match: *` header), or content could change after validation.
    """
```

`src/repositories/users.py`, after `get_profile`:

```python
    async def get_profile_for_update(self, user_id: UUID) -> Profile | None:
        """Re-reads even if the row is already in the identity map."""
        return await self._session.get(Profile, user_id, populate_existing=True, with_for_update=True)
```

```python
# src/services/avatars.py
from dataclasses import dataclass
from datetime import timedelta
from re import compile as compile_pattern
from uuid import UUID, uuid4

from structlog import get_logger

from src.core.errors import DomainError, ErrorCode
from src.core.ports import ObjectStorage, ObjectStorageError, PresignedUpload, StoredObject
from src.db.session import UnitOfWork
from src.models.enums import UserStatus
from src.models.identity import Profile
from src.repositories.users import UserRepository

MAX_AVATAR_BYTES = 5 * 1024 * 1024
_UPLOAD_TTL = timedelta(minutes=10)
_EXTENSIONS = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}
_OBJECT_NAME = compile_pattern(r"[0-9a-f]{32}\.(jpg|png|webp)")
_logger = get_logger(__name__)


@dataclass(frozen=True)
class AvatarUpload:
    object_key: str
    presigned: PresignedUpload


class AvatarService:
    def __init__(self, *, uow: UnitOfWork, users: UserRepository, storage: ObjectStorage) -> None:
        self._uow = uow
        self._users = users
        self._storage = storage

    async def upload_url(self, user_id: UUID, content_type: str, size_bytes: int) -> AvatarUpload:
        object_key = f"{_prefix(user_id)}{uuid4().hex}.{_EXTENSIONS[content_type]}"
        presigned = await self._storage.presign_upload(
            key=object_key,
            content_type=content_type,
            size_bytes=size_bytes,
            expires_in=_UPLOAD_TTL,
        )
        return AvatarUpload(object_key, presigned)

    async def confirm(self, user_id: UUID, object_key: str) -> Profile:
        """Storage I/O happens outside transactions, so no row lock waits on the network."""
        extension = _extension_of(user_id, object_key)
        async with self._uow.begin():
            current = await self._users.get_profile(user_id)
        if current is None:
            raise _not_found()
        if current.avatar_key == object_key:
            return current  # retry of a confirmed upload
        stored = await self._storage.describe(object_key)
        if stored is None:
            raise _not_found()
        if not _is_acceptable(stored, extension) or not await self._storage.scan(object_key):
            await self._discard(object_key)
            raise DomainError(ErrorCode.UPLOAD_REJECTED, "The uploaded file was rejected.")
        async with self._uow.begin():
            user = await self._users.get_for_update(user_id)  # erasure takes the same lock
            if user is None or user.status is not UserStatus.ACTIVE:
                raise DomainError(ErrorCode.UNAUTHENTICATED, "Account is not active.")
            profile = await self._users.get_profile_for_update(user_id)
            if profile is None:
                raise _not_found()
            previous_key = profile.avatar_key
            profile.avatar_key = object_key
        if previous_key is not None and previous_key != object_key:
            await self._discard(previous_key)
        return profile

    async def _discard(self, object_key: str) -> None:
        """Best effort: a leftover object must not turn a finished request into a 500."""
        try:
            await self._storage.delete(object_key)
        except ObjectStorageError:
            _logger.warning("avatar.delete_failed", object_key=object_key)


def _prefix(user_id: UUID) -> str:
    return f"avatars/{user_id}/"


def _extension_of(user_id: UUID, object_key: str) -> str:
    """Only keys of the shape issued to this user; anything else is reported as missing."""
    prefix = _prefix(user_id)
    found = _OBJECT_NAME.fullmatch(object_key.removeprefix(prefix))
    if not object_key.startswith(prefix) or found is None:
        raise _not_found()
    return found.group(1)


def _is_acceptable(stored: StoredObject, extension: str) -> bool:
    """Size cap and magic bytes against the type declared at upload time (kept in the key)."""
    if stored.size_bytes > MAX_AVATAR_BYTES:
        return False
    head = stored.head
    if extension == "jpg":
        return head.startswith(b"\xff\xd8\xff")
    if extension == "png":
        return head.startswith(b"\x89PNG\r\n\x1a\n")
    return head.startswith(b"RIFF") and head[8:12] == b"WEBP"


def _not_found() -> DomainError:
    return DomainError(ErrorCode.NOT_FOUND, "Not found.")
```

`src/services/factory.py`:

```python
    def avatars(self) -> AvatarService:
        return AvatarService(
            uow=self._uow(),
            users=UserRepository(self._session),
            storage=self._deps.storage,
        )
```

**Step 4:** `uv run pytest tests/integration/test_avatar_service.py -q && uv run mypy src tests`. Expected: PASS.

**Step 5: Commit**

```bash
git add src/core/ports.py src/repositories/users.py src/services tests/integration/test_avatar_service.py
git commit -m "feat(me): add avatar upload service (TASK-001 P2)"
```

#### Task 24.2: Routes and `avatar_url`

**Step 1: Failing tests**

```python
# tests/e2e/test_avatar.py
from http import HTTPStatus

from httpx import AsyncClient
from pytest import mark
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.state import AppState
from src.core.security import PasswordHasher
from src.integrations.stub_gateways import UnconfiguredObjectStorage
from tests.e2e.conftest import bearer, login
from tests.fakes.storage import InMemoryObjectStorage
from tests.helpers import create_user

pytestmark = mark.integration

_PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 100
_UPLOAD_URL = "/api/v1/me/avatar/upload-url"
_CONFIRM = "/api/v1/me/avatar/confirm"
_UPLOAD_BODY = {"content_type": "image/png", "size_bytes": 108}


async def test__avatar__upload_then_confirm_exposes_the_url_on_me(
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    object_storage: InMemoryObjectStorage,
) -> None:
    await create_user(db_session, hasher, email="player@example.com")
    headers = bearer((await login(client, "player@example.com"))["access_token"])

    upload = (await client.post(_UPLOAD_URL, json=_UPLOAD_BODY, headers=headers)).json()
    object_storage.put(upload["object_key"], _PNG)
    confirmed = await client.post(
        _CONFIRM, json={"object_key": upload["object_key"]}, headers=headers
    )
    me = await client.get("/api/v1/me", headers=headers)

    expected_url = object_storage.url_for(upload["object_key"])
    assert set(upload) == {"upload_url", "object_key", "required_headers", "expires_at"}
    assert confirmed.status_code == HTTPStatus.OK
    assert confirmed.json() == me.json()["profile"]
    assert confirmed.json()["avatar_url"] == expected_url


@mark.parametrize(
    "body",
    [
        {"content_type": "image/gif", "size_bytes": 10},
        {"content_type": "image/png", "size_bytes": 0},
        {"content_type": "image/png", "size_bytes": 5 * 1024 * 1024 + 1},
    ],
)
async def test__avatar__invalid_upload_request_is_422(
    body: dict[str, str | int],
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
) -> None:
    await create_user(db_session, hasher, email="player@example.com")
    headers = bearer((await login(client, "player@example.com"))["access_token"])

    response = await client.post(_UPLOAD_URL, json=body, headers=headers)

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY


async def test__avatar__without_object_storage_is_not_available(
    client: AsyncClient,
    app_state: AppState,
    db_session: AsyncSession,
    hasher: PasswordHasher,
) -> None:
    user = await create_user(db_session, hasher, email="player@example.com")
    headers = bearer((await login(client, "player@example.com"))["access_token"])
    app_state.object_storage = UnconfiguredObjectStorage()
    key = f"avatars/{user.id}/0123456789abcdef0123456789abcdef.png"

    upload = await client.post(_UPLOAD_URL, json=_UPLOAD_BODY, headers=headers)
    confirm = await client.post(_CONFIRM, json={"object_key": key}, headers=headers)

    assert upload.status_code == HTTPStatus.BAD_GATEWAY
    assert confirm.status_code == HTTPStatus.BAD_GATEWAY
    assert (await client.get("/api/v1/me", headers=headers)).status_code == HTTPStatus.OK
```

**Step 2:** Run. Expected: FAIL with 404.

**Step 3: Implement**

`src/services/profile.py`: take the storage port and expose the URL mapping.

```python
    def __init__(self, *, uow: UnitOfWork, users: UserRepository, storage: ObjectStorage) -> None:
        self._uow = uow
        self._users = users
        self._storage = storage

    def avatar_url(self, profile: Profile) -> str | None:
        return self._storage.url_for(profile.avatar_key) if profile.avatar_key else None
```

`ServiceBuilder.profile()` passes `storage=self._deps.storage` (it is the only constructor call).

`src/api/v1/me/schemas.py` (import `datetime`, `StrEnum`; remove the "P1 always null" comment so the field reads `avatar_url: str | None`):

```python
class AvatarContentType(StrEnum):
    JPEG = "image/jpeg"
    PNG = "image/png"
    WEBP = "image/webp"


class UploadUrlRequest(StrictRequest):
    content_type: AvatarContentType
    size_bytes: int = Field(gt=0, le=MAX_AVATAR_BYTES)  # from src.services.avatars


class UploadUrlResponse(BaseModel):
    upload_url: str
    object_key: str
    required_headers: dict[str, str]
    expires_at: datetime


class ConfirmUploadRequest(StrictRequest):
    object_key: str = Field(min_length=1, max_length=255)
```

`src/api/providers.py`:

```python
async def get_avatar_service(builder: BuilderDep) -> AvatarService:
    return builder.avatars()
```

`src/api/v1/me/routes.py`: replace `_to_me` with the two mappers below, pass `service.avatar_url(profile)` from `get_me` and `update_me`, and add the routes.

```python
def _to_me(
    user: User, profile: Profile, principal: Principal, avatar_url: str | None
) -> MeResponse:
    return MeResponse(
        user=to_user_brief(user),
        profile=_to_profile(profile, avatar_url),
        trainer_id=principal.trainer_id,
        impersonated_by=principal.act,
    )


def _to_profile(profile: Profile, avatar_url: str | None) -> ProfileResponse:
    return ProfileResponse(
        first_name=profile.first_name,
        last_name=profile.last_name,
        phone=profile.phone,
        school=profile.school,
        timezone=profile.timezone,
        avatar_url=avatar_url,
    )
```

```python
@router.post(
    "/avatar/upload-url",
    response_model=UploadUrlResponse,
    summary="Get a presigned avatar upload URL",
    operation_id="me_avatar_upload_url",
    responses=error_responses(
        ErrorCode.UNAUTHENTICATED,
        ErrorCode.PASSWORD_CHANGE_REQUIRED,
        ErrorCode.VALIDATION_ERROR,
        ErrorCode.NOT_AVAILABLE,
    ),
)
async def avatar_upload_url(
    body: UploadUrlRequest,
    principal: Annotated[Principal, Depends(get_gated_principal)],
    service: Annotated[AvatarService, Depends(get_avatar_service)],
) -> UploadUrlResponse:
    upload = await service.upload_url(principal.user_id, body.content_type, body.size_bytes)
    return UploadUrlResponse(
        upload_url=upload.presigned.url,
        object_key=upload.object_key,
        required_headers=dict(upload.presigned.headers),
        expires_at=upload.presigned.expires_at,
    )


@router.post(
    "/avatar/confirm",
    response_model=ProfileResponse,
    summary="Validate and save an uploaded avatar",
    operation_id="me_avatar_confirm",
    responses=error_responses(
        ErrorCode.UNAUTHENTICATED,
        ErrorCode.PASSWORD_CHANGE_REQUIRED,
        ErrorCode.NOT_FOUND,
        ErrorCode.UPLOAD_REJECTED,
        ErrorCode.NOT_AVAILABLE,
    ),
)
async def avatar_confirm(
    body: ConfirmUploadRequest,
    principal: Annotated[Principal, Depends(get_gated_principal)],
    service: Annotated[AvatarService, Depends(get_avatar_service)],
    profiles: _ProfileServiceDep,
) -> ProfileResponse:
    profile = await service.confirm(principal.user_id, body.object_key)
    return _to_profile(profile, profiles.avatar_url(profile))
```

**Step 4:** `uv run ruff format . && uv run ruff check . && uv run mypy src tests && uv run pytest -q`. Expected: PASS.

**Step 5: Commit**

```bash
git add src tests/e2e/test_avatar.py
git commit -m "feat(me): avatar upload endpoints and avatar_url (TASK-001 P2)"
```

---

### Task 25: Tenant isolation, permission matrix and route-guard tests

These are the regression nets for the whole epic (NFR security). They add no production code unless they fail.

**Files:**
- Create: `tests/e2e/test_tenant_isolation.py`, `tests/e2e/test_permission_matrix.py`, `tests/unit/test_route_guards.py`

**Step 1: Write the tests**

`tests/unit/test_route_guards.py`: build the production app via `create_app(...)` with no lifespan (do not start it), walk `app.routes`, and assert every route whose path starts with `/api/v1/trainer/` has `require_tenant_scope` and a `require_role` dependency in its dependant tree (flatten `route.dependant.dependencies` recursively, compare `call` identity; `require_role` returns a closure, so compare `__qualname__` containing `require_role`). Also assert that every path under `/api/v1/me/` except those in an explicit allow-list (`/me/contexts` etc. are all role-guarded; the list is empty by default) has some dependency named `get_principal`/`require_role`. A new unguarded route then fails CI by construction.

`tests/e2e/test_tenant_isolation.py` (two trainers, A and B, each with a player, a coach, a share link): for every trainer-scoped read and write endpoint, a token issued for trainer A against a resource id of trainer B returns 404 (not 403), and B's data is unchanged. Table-drive with `mark.parametrize` over `(method, path_template, body)`: `/trainer/players/{b_player}/availability`, `/trainer/coaches/{b_coach}/availability`, `/trainer/coaches/{b_coach}/deactivate` (POST), `/trainer/share-links/{b_link}` (DELETE), `/coaches/{b_coach}` (GET). Add one case proving a player linked to both trainers sees only the active tenant's coach through `/coaches/{id}` and that after `switch-context` the previous tenant's coach turns 404.

`tests/e2e/test_permission_matrix.py`: a single parametrized table `(role, method, path, expected_status_class)` over roles `trainer, coach, player, child, super_admin, anonymous` and the P2 endpoints; assert 401 for anonymous, 403 for wrong role, and 2xx/4xx-not-403 for the right role (use ids that do not exist for the right role case, so the expected result is 404/422, never 403/401). The matrix doubles as living documentation of RBAC.

**Step 2:** Run `uv run pytest tests/unit/test_route_guards.py tests/e2e/test_tenant_isolation.py tests/e2e/test_permission_matrix.py -q`. Any failure is a real defect in Tasks 14-21: fix it in the owning module with its own commit (`fix(...)`), then re-run.

**Step 3: Commit**

```bash
git add -A
git commit -m "test(security): tenant isolation, permission matrix and route-guard coverage (TASK-001 P2)"
```

---

### Task 26: Spec and documentation updates, final verification

**Files:**
- Modify: `specs/architect-architecture.md` (P2 data model, tenancy rules, switch-context sequence, ports), `specs/api-designer-spec.md` (corrections: `birth_date`/`gender` nullable, `Idempotency-Key` deferred, `UserBrief.email` is a plain string, `POST /auth/register` dual response and optional-field request model (P2-D13..D19), `share_link.redeemed` audit, `WRONG_LINK_KIND`, `CHILD_CANNOT_REDEEM`, `ACCOUNT_EXISTS`, email-change `403` codes and 3/hour limit (P2-D20..D23), `502 NOT_AVAILABLE` on both avatar routes, `ObjectStorage.confirm` wording replaced by `describe` + `scan`), `specs/MANIFEST.md` (key decisions P2-D1..D25), `README.md` (run notes: `APP_PUBLIC_BASE_URL`, object storage not configured)
- Do NOT create new unprefixed `.md` files (AGENTS.md naming rule). Do not duplicate content: reference the plan's decision table by ID.

**Step 1:** `grep -n "P2-D" specs/*.md` must be empty before and non-empty after, so the diff is reviewable.

**Step 2: Full verification (DoD tier for an epic phase)**

```bash
uv run ruff format --check . && uv run ruff check .
uv run mypy src tests
uv run pytest -q                      # expect all green, count > 138
uv run alembic upgrade head && uv run alembic downgrade -1 && uv run alembic upgrade head
```
Then walk `.claude/DOD.md` and tick every item in the verify report (the `/verify` skill produces it; this plan only lists the commands).

**Step 3: Commit**

```bash
git add -A
git commit -m "docs(specs): record P2 tenancy, profile graph and API corrections (TASK-001)"
```

---

## Risks and notes

| Risk | Mitigation |
|---|---|
| Switch-context replay can hand back a stale tenant | Task 6 reads the tenant from the successor row and re-guards it; Task 7 refuses a replay for a different tenant |
| Single-use coach link redeemed twice under load | Row lock plus conditional `UPDATE ... RETURNING` (Task 21.2), proven by the 20-way test (Task 22) |
| `share_code` is a query parameter, so access logs record it | Coach codes are also bound to `target_email` and single use; check proxy and uvicorn log retention before production |
| `ACCOUNT_EXISTS` reveals that an email is registered to anyone holding a valid static code | Spec behaviour; bounded only by the per-IP limit (open item 6) |
| Constraint name drift breaks error translation | `tests/unit/test_db_errors.py` plus the constraint tests in Task 3 use the real names; a rename fails both |
| `EmailStr` rejects the synthetic child address in responses | `UserBrief.email` becomes `str` (Task 16); the e2e test covers `/me` for a child |
| Presigned PUT stays valid after confirm and could overwrite the validated object | Adapter requirement recorded on the port (Task 24.1); verify when the real adapter is written |
| Unconfirmed uploads and erased users leave orphan objects | Bucket lifecycle rule and the follow-up purge job (OI-03.1) |
| Rare deadlock: a new reset/verify request while an email change confirms | Postgres aborts one request; the client retries |
| Object storage choice unmade | Port plus stub (D5); avatar endpoints return 502 until configured |
| Principal cache stale after link/coach changes | Every mutating service invalidates the affected user (grep `invalidate(` in Tasks 13, 15, 20, 21) |
| Raising inside `uow.begin()` rolls back audit/event rows | Services return the `DomainError` out of the block and raise after commit where the side effect must persist (Task 7) |

## Open items for the user

1. P2-D5: pick the object store (S3-compatible, MinIO for local) or accept the stub for P2.
2. P2-D3: confirm "no automatic coach move between trainers" (trainer must deactivate first).
3. P2-D4: `Idempotency-Key` deferred to P4: confirm.
4. P2-D8: parent notification when a child tries to redeem is deferred to P4: confirm.
5. P2-D10: `trainer_profiles` carries only `business_name`, `slug`, `logo_key`: confirm that no further trainer profile fields are needed in the UI.
6. P2-D18: resolved 2026-12-23, stricter class of 10/min per IP.
7. P2-D14: accepted 2026-12-23, single optional-field request model.
8. P2-D20 and D21: confirm the two extra `403` restrictions on email change.
9. Email change sends no notice to the old address (not in any requirement): decide whether to add one before production.
