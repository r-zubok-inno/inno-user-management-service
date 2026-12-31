# Epic-01 P4: Child & Branding Implementation Plan

**Task:** TASK-001

> **For Claude:** Use `git-worktrees` to create isolated workspace, then implement with `coder` skill.

**Goal:** Add parent purchase approvals (with expiry), close the remaining child-login restrictions, add trainer branding with a public endpoint, and put camp registration behind its Epic-08 port.

**Architecture:** Same layering as P0-P3 (`routes -> services -> repositories -> models`), one migration `0005`, cross-epic calls behind Protocols in `core/ports.py`. Approval expiry is decided by `Clock` with a committed lazy flip (TASK-002 R-03). Uploaded logos go to a private `uploads/` prefix and only validated bytes are published.

**Tech Stack:** Python 3.14, FastAPI, SQLAlchemy 2 async, Alembic, PostgreSQL 16, Redis, ARQ, `defusedxml` (new).

---

## Scope

| In | Out (and why) |
|:---|:---|
| FR-035 approvals: list, approve, deny, expiry, idempotency, emails | An HTTP endpoint that *creates* a purchase. Epic-02/05 own purchases and call `ApprovalService.request` |
| FR-036 leftovers: blocked-share-link notice, parent-only route guard | Child login itself (delivered in P2, P2-D7). Cascade on parent deactivation (D-05, open). Erasing a child login alone (DPO, open) |
| FR-053 branding + public endpoint | Slug change (not in `UpdateBranding`). Object purge (OI-03.1). A real S3 adapter |
| FR-031: `CampSubmissionReader` port and stub | **The conversion itself.** See P4-D9 |
| | `Idempotency-Key` on `POST /me/players` (P2-D4 moved it to "P4"; not in this request). The table built here supports it |

## Decisions taken in this plan

Items marked **CONFIRM** are assumptions. The plan proceeds with them unless you change them.

| Id | Question | Decision | Reason |
|:---|:---|:---|:---|
| P4-D1 | Who creates approvals? | `ApprovalService.request(...)`, an in-process API. Returns `None` when no approval is needed. Repeating it for the same open `(player, subject)` returns the existing row | No purchase route exists here. A child double-click must not create two approvals |
| P4-D2 | What does approve call? | New port `PurchaseGateway.complete(...)`, 5 s timeout, **idempotent by `approval_id`** (adapter requirement). Stub raises `502 NOT_AVAILABLE` and the row stays `pending` | Spec: call inside the same transaction. A commit can fail after the gateway succeeded, so the retry must not charge twice. Review fix: any failure except `PurchaseNotChargedError` commits `charge_unconfirmed_at` (migration `0006`), which blocks expiry until the outcome is known. A retried approve confirms or declines it through `complete`; deny, approve after `expires_at` and approve after the trainer link ended never charge and settle it through `cancel`. After `cancel` answers `NOT_CHARGED`, `complete` for that `approval_id` raises `PurchaseNotChargedError` |
| P4-D3 | Approve after the link ended, the child was removed or the trainer was deactivated? | `409 INVALID_STATE_TRANSITION`. Deny stays allowed | Money must not move for a relationship that no longer exists. **CONFIRM** |
| P4-D4 | Which decisions notify the child? | Deny only (FR-035 text). Skipped for synthetic mailboxes | **CONFIRM** whether approve also notifies |
| P4-D5 | Which outcomes are stored for idempotent replay? | Successful `200` only. `404/409/502` release the key | R-03: the retry recomputes the same `409`. A `502` must be retryable with the same key |
| P4-D6 | How long are idempotency keys kept? | 24 h, purged nightly. Erasure deletes them | The stored response holds `parent_note` (free text). **CONFIRM** |
| P4-D7 | How often is the parent told about a blocked link? | Once per child per UTC day (fixed window), only for a redeemable `player_static` code, never for an impersonated attempt | Otherwise a child can flood the parent's mailbox |
| P4-D8 | How is SVG handled? | `defusedxml` + element/attribute allowlist, DTD rejected, no `style`, only local `#` references. Closes the brainstorm open question | A stripping allowlist is about 80 lines and auditable. General HTML sanitisers do not model SVG references |
| P4-D9 | Camp conversion | Port + stub only. The route still answers `502 NOT_AVAILABLE` | G-06: no payload, no acceptance criteria. See Task 12 for the security blocker |
| P4-D10 | Stale public branding | Redis 300 s, deleted on change and erasure. `Cache-Control: max-age=300` as specified | A client can be stale for up to 10 min in the worst case. Deactivating a trainer does not delete the key: stale up to 5 min |

## File map

| Action | Path | Purpose |
|:---|:---|:---|
| Create | `src/db/migrations/versions/0005_child_branding.py` | `purchase_approvals`, `idempotency_keys`, branding columns |
| Create | `src/models/approvals.py` | `PurchaseApproval`, `IdempotencyKey` |
| Create | `src/repositories/approvals.py`, `src/repositories/idempotency.py` | data access |
| Create | `src/services/approvals.py` | request, list, approve, deny, expiry |
| Create | `src/services/branding.py`, `src/services/storage_calls.py`, `src/core/images.py`, `src/core/svg.py` | branding, shared storage helpers |
| Create | `src/api/v1/me/approvals.py`, `approval_schemas.py`; `src/api/v1/trainer/branding.py`, `branding_schemas.py` | routes |
| Modify | `core/ports.py`, `core/rate_limit.py`, `models/enums.py`, `models/profiles.py`, `integrations/stub_gateways.py` | ports, jobs, columns |
| Modify | `services/factory.py`, `services/registration.py`, `services/erasure.py`, `repositories/erasure.py` | wiring, child notice, GDPR |
| Modify | `jobs/identity_jobs.py`, `jobs/worker.py` | 3 email jobs, 2 crons |
| Modify | `api/deps.py`, `api/providers.py`, `api/state.py`, `api/lifespan.py`, `api/v1/router.py`, `api/v1/public/*`, `api/v1/auth/routes.py` | wiring |

All `src/` paths below are relative to the repository root. Run all commands from the worktree root. Integration and e2e tests need Docker.

**Per-task gate** (before each commit):

```bash
uv run pytest -q && uv run ruff check . && uv run ruff format --check . && uv run mypy .
```

The project instructions require `/verify` before every commit that changes code.

No new `ErrorCode` is needed (`APPROVAL_NOT_PENDING`, `IDEMPOTENCY_KEY_REUSED`, `CHILD_FORBIDDEN`, `UPLOAD_REJECTED`, `NOT_AVAILABLE` exist), so `tests/unit/test_errors.py` keeps its count.

Three existing tests fail as soon as a route is added. Update them in the same task as the route:
`tests/e2e/test_permission_matrix.py` (`_MATRIX` / `_OUTSIDE_MATRIX`), `tests/unit/test_route_guards.py` (`_PUBLIC_ROUTES`), `tests/e2e/test_tenant_isolation.py` (new tenant-scoped reads/writes).

---

# Phase A: Purchase approvals

### Task 1: Schema and models

**Files:**
- Create: `src/models/approvals.py`, `src/db/migrations/versions/0005_child_branding.py`
- Modify: `src/models/enums.py`, `src/models/profiles.py` (`TrainerProfile`), `tests/conftest.py` (`_truncate`), `src/db/migrations/env.py` (only if it imports model modules one by one: add `approvals`)
- Test: `tests/integration/test_migrations.py`

**Step 1: Failing tests**

Add `"purchase_approvals", "idempotency_keys"` to `_EXPECTED_TABLES` and:

```python
@mark.parametrize(
    ("amount_cents", "token_amount"), [(None, None), (100, 1), (0, None), (None, 0)]
)
async def test__purchase_approvals__requires_exactly_one_positive_amount(
    db_session: AsyncSession,
    hasher: PasswordHasher,
    clock: FrozenClock,
    amount_cents: int | None,
    token_amount: int | None,
) -> None:
    trainer = await create_trainer(db_session, hasher)
    parent = await create_user(db_session, hasher, email="parent@example.com")
    child = await create_player_profile(db_session, parent, is_dependent=True)

    with raises(IntegrityError, match="ck_purchase_approvals_amount"):
        async with db_session.begin():
            db_session.add(
                PurchaseApproval(
                    player_profile_id=child.id,
                    parent_user_id=parent.id,
                    trainer_id=trainer.id,
                    subject_type="event",
                    subject_id=uuid7(),
                    amount_cents=amount_cents,
                    token_amount=token_amount,
                    status=ApprovalStatus.PENDING,
                    requested_at=clock.now(),
                    expires_at=clock.now() + timedelta(hours=48),
                )
            )


async def test__trainer_profiles__rejects_malformed_colour(
    db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    trainer = await create_trainer(db_session, hasher)

    with raises(IntegrityError, match="ck_trainer_profiles_primary_colour"):
        async with db_session.begin():
            await db_session.execute(
                text("UPDATE trainer_profiles SET primary_colour = 'red' WHERE user_id = :id"),
                {"id": trainer.id},
            )
```

Run: `uv run pytest tests/integration/test_migrations.py -q`
Expected: FAIL with `ImportError: cannot import name 'ApprovalStatus'`.

**Step 2: Implement**

`src/models/enums.py`:

```python
class ApprovalStatus(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    DENIED = "denied"
    EXPIRED = "expired"
```

`src/models/approvals.py`:

```python
from datetime import datetime
from uuid import UUID, uuid7

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, String, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from src.db.base import Base
from src.models.columns import TimestampMixin, enum_column
from src.models.enums import ApprovalStatus


class PurchaseApproval(TimestampMixin, Base):
    """A child's purchase waiting for the parent (FR-035, BR-009)."""

    __tablename__ = "purchase_approvals"
    __table_args__ = (
        CheckConstraint(
            "(amount_cents IS NULL) <> (token_amount IS NULL) "
            "AND coalesce(amount_cents, token_amount) > 0",
            name="amount",
        ),
        Index("ix_purchase_approvals_parent_status_expires", "parent_user_id", "status", "expires_at"),
        Index("ix_purchase_approvals_pending", "expires_at", postgresql_where=text("status = 'pending'")),
        # One open request per child and subject (P4-D1).
        Index(
            "uq_purchase_approvals_open_subject",
            "player_profile_id",
            "subject_type",
            "subject_id",
            unique=True,
            postgresql_where=text("status = 'pending'"),
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid7)
    player_profile_id: Mapped[UUID] = mapped_column(
        ForeignKey("player_profiles.id", ondelete="RESTRICT")
    )
    parent_user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    trainer_id: Mapped[UUID] = mapped_column(
        ForeignKey("trainer_profiles.user_id", ondelete="RESTRICT")
    )
    subject_type: Mapped[str] = mapped_column(String(32))
    subject_id: Mapped[UUID]
    amount_cents: Mapped[int | None] = mapped_column(Integer)  # USD only
    token_amount: Mapped[int | None] = mapped_column(Integer)
    status: Mapped[ApprovalStatus] = mapped_column(enum_column(ApprovalStatus, "status"))
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    responded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    parent_note: Mapped[str | None] = mapped_column(String(500))  # scrubbed on erasure


class IdempotencyKey(TimestampMixin, Base):
    __tablename__ = "idempotency_keys"
    __table_args__ = (
        UniqueConstraint("principal_id", "key", name="uq_idempotency_keys_principal_key"),
        Index("ix_idempotency_keys_created_at", "created_at"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid7)
    principal_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    key: Mapped[str] = mapped_column(String(200))
    endpoint: Mapped[str] = mapped_column(String(200))
    request_hash: Mapped[str] = mapped_column(String(64))
    # NULL only inside the reserving transaction.
    response_status: Mapped[int | None] = mapped_column(Integer)
    response_body: Mapped[dict[str, str | int | None] | None] = mapped_column(JSONB)
```

`TrainerProfile` in `src/models/profiles.py`: add `__table_args__` and columns.

```python
    __table_args__ = (
        CheckConstraint(r"primary_colour ~ '^#[0-9A-Fa-f]{6}$'", name="primary_colour"),
        CheckConstraint(r"secondary_colour ~ '^#[0-9A-Fa-f]{6}$'", name="secondary_colour"),
    )
    primary_colour: Mapped[str | None] = mapped_column(CHAR(7))
    secondary_colour: Mapped[str | None] = mapped_column(CHAR(7))
    address: Mapped[str | None] = mapped_column(String(255))
    website: Mapped[str | None] = mapped_column(String(255))
    description: Mapped[str | None] = mapped_column(Text)
```

Migration `0005_child_branding.py` (`revision = "0005"`, `down_revision = "0004"`). Mirror the models exactly; `test__migration__matches_orm_metadata` enforces it. Rules:

- Wrap every check-constraint name in `op.f("ck_<table>_<name>")`. Without it the naming convention prefixes the name twice (the reason migration `0003` exists).
- Explicit names for PK/FK/UQ as in `0004` (`pk_purchase_approvals`, `fk_purchase_approvals_parent_user_id_users`, ...), every FK `ondelete="RESTRICT"`.
- Both tables get `created_at`/`updated_at` (copy `_timestamps()` from `0004`).
- Create the four approval/idempotency indexes with `op.create_index(..., unique=..., postgresql_where=sa.text("status = 'pending'"))`.
- Copy `_grant_app_role()` from `0004` and call it last in `upgrade()`.
- `downgrade()`: drop both tables, then the two constraints (`op.drop_constraint(op.f(...), "trainer_profiles", type_="check")`) and the five columns.

Add `idempotency_keys, purchase_approvals, ` to the `TRUNCATE` list in `tests/conftest.py`.

**Step 3:** `uv run pytest tests/integration/test_migrations.py -q` -> PASS (includes the downgrade/upgrade roundtrip).

**Step 4:** `git commit -m "feat(db): add purchase approvals, idempotency keys and branding columns (TASK-001 P4)"`

---

### Task 2: Repositories

**Files:**
- Create: `src/repositories/approvals.py`, `src/repositories/idempotency.py`
- Test: `tests/integration/test_repositories.py`

**Step 1: Failing tests** (helper `_approval(...)` goes to `tests/helpers.py` as `create_approval`, building the row from Task 1 with `expires_at = requested_at + 48h`):

```python
async def test__approval_repository__expire_due_flips_only_due_pending_rows(
    db_session: AsyncSession, hasher: PasswordHasher, clock: FrozenClock
) -> None:
    due, fresh = await _two_approvals(db_session, hasher, clock)  # fresh: requested 1 h later

    async with db_session.begin():
        flipped = await ApprovalRepository(db_session).expire_due(due.expires_at, limit=10)

    assert flipped == [due.id]  # boundary: expires_at == now is expired; `fresh` stays


async def test__idempotency_repository__second_reserve_returns_the_first_row(
    db_session: AsyncSession, hasher: PasswordHasher, clock: FrozenClock
) -> None:
    user = await create_user(db_session, hasher, email="parent@example.com")
    async with db_session.begin():
        repository = IdempotencyRepository(db_session)
        first = await repository.reserve(user.id, "k1", "POST /a", "h1", now=clock.now())
        second = await repository.reserve(user.id, "k1", "POST /a", "h2", now=clock.now())

    assert first is None
    assert second is not None and second.request_hash == "h1"
```

Run: `uv run pytest tests/integration/test_repositories.py -q` -> FAIL (ImportError).

**Step 2: Implement**

```python
# src/repositories/approvals.py
class ApprovalRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    def add(self, approval: PurchaseApproval) -> None:
        self._session.add(approval)

    async def flush(self) -> None:
        await self._session.flush()

    async def get_for_update(self, parent_id: UUID, approval_id: UUID) -> PurchaseApproval | None:
        """Scoped to the parent: another parent's row does not exist."""
        result = await self._session.execute(
            select(PurchaseApproval)
            .where(
                PurchaseApproval.id == approval_id,
                PurchaseApproval.parent_user_id == parent_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        return result.scalar_one_or_none()

    async def find_pending(
        self, player_id: UUID, subject_type: str, subject_id: UUID
    ) -> PurchaseApproval | None:
        result = await self._session.execute(
            select(PurchaseApproval)
            .where(
                PurchaseApproval.player_profile_id == player_id,
                PurchaseApproval.subject_type == subject_type,
                PurchaseApproval.subject_id == subject_id,
                PurchaseApproval.status == ApprovalStatus.PENDING,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        return result.scalar_one_or_none()

    async def list_for_parent(
        self, parent_id: UUID, status: ApprovalStatus, page: PageRequest, *, now: datetime
    ) -> list[PurchaseApproval]:
        """One expiry predicate for read and write paths (TASK-002 R-03)."""
        pending = PurchaseApproval.status == ApprovalStatus.PENDING
        match status:
            case ApprovalStatus.PENDING:
                condition = and_(pending, PurchaseApproval.expires_at > now)
            case ApprovalStatus.EXPIRED:
                condition = or_(
                    PurchaseApproval.status == ApprovalStatus.EXPIRED,
                    and_(pending, PurchaseApproval.expires_at <= now),
                )
            case _:
                condition = PurchaseApproval.status == status
        result = await self._session.execute(
            select(PurchaseApproval)
            .where(
                PurchaseApproval.parent_user_id == parent_id,
                condition,
                keyset_after(PurchaseApproval.created_at, PurchaseApproval.id, page.after),
            )
            .order_by(PurchaseApproval.created_at, PurchaseApproval.id)
            .limit(page.fetch_size)
        )
        return list(result.scalars())

    async def expire_due(self, now: datetime, limit: int) -> list[UUID]:
        """SKIP LOCKED: never waits on an approve that holds the row."""
        due = (
            select(PurchaseApproval.id)
            .where(
                PurchaseApproval.status == ApprovalStatus.PENDING,
                PurchaseApproval.expires_at <= now,
            )
            .order_by(PurchaseApproval.expires_at)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        result = await self._session.execute(
            update(PurchaseApproval)
            .where(PurchaseApproval.id.in_(due))
            .values(status=ApprovalStatus.EXPIRED)
            .returning(PurchaseApproval.id)
            .execution_options(synchronize_session=False)
        )
        return list(result.scalars())
```

```python
# src/repositories/idempotency.py
class IdempotencyRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def reserve(
        self, principal_id: UUID, key: str, endpoint: str, request_hash: str, *, now: datetime
    ) -> IdempotencyKey | None:
        """None: reserved by this transaction. A row: the key was already used.

        ON CONFLICT waits for a concurrent holder to commit or roll back.
        """
        inserted = await self._session.execute(
            insert(IdempotencyKey)  # sqlalchemy.dialects.postgresql.insert
            .values(
                id=uuid7(),
                principal_id=principal_id,
                key=key,
                endpoint=endpoint,
                request_hash=request_hash,
                created_at=now,
            )
            .on_conflict_do_nothing(index_elements=["principal_id", "key"])
            .returning(IdempotencyKey.id)
        )
        if inserted.scalar_one_or_none() is not None:
            return None
        result = await self._session.execute(self._by_key(principal_id, key))
        return result.scalar_one()

    async def complete(
        self, principal_id: UUID, key: str, *, status: int, body: dict[str, str | int | None]
    ) -> None:
        await self._session.execute(
            update(IdempotencyKey)
            .where(IdempotencyKey.principal_id == principal_id, IdempotencyKey.key == key)
            .values(response_status=status, response_body=body)
        )

    async def release(self, principal_id: UUID, key: str) -> None:
        await self._session.execute(
            delete(IdempotencyKey).where(
                IdempotencyKey.principal_id == principal_id, IdempotencyKey.key == key
            )
        )

    async def delete_older_than(self, cutoff: datetime, limit: int) -> int:
        due = select(IdempotencyKey.id).where(IdempotencyKey.created_at < cutoff).limit(limit)
        result = await self._session.execute(
            delete(IdempotencyKey)
            .where(IdempotencyKey.id.in_(due))
            .execution_options(synchronize_session=False)
        )
        return cast("CursorResult[Any]", result).rowcount

    def _by_key(self, principal_id: UUID, key: str) -> Select[tuple[IdempotencyKey]]:
        return select(IdempotencyKey).where(
            IdempotencyKey.principal_id == principal_id, IdempotencyKey.key == key
        )
```

**Step 3:** tests PASS. **Step 4:** `git commit -m "feat(repositories): add approval and idempotency repositories (TASK-001 P4)"`

---

### Task 3: `PurchaseGateway` port and `ApprovalService.request`

**Files:**
- Modify: `src/core/ports.py`, `src/integrations/stub_gateways.py`, `src/services/factory.py` (`ServiceDeps.purchases`, `ServiceBuilder.approvals()`), `src/api/state.py`, `src/api/lifespan.py`
- Modify (they construct `ServiceDeps`/`AppState`): `tests/conftest.py`, `tests/e2e/conftest.py`, `tests/integration/test_auth_service_sessions.py`
- Create: `src/services/approvals.py`, `tests/fakes/purchases.py`, `tests/integration/test_approval_service.py`

**Step 1: Failing tests**

```python
pytestmark = mark.integration

_SUBJECT = uuid7()


@fixture
async def family(
    db_session: AsyncSession, hasher: PasswordHasher, clock: FrozenClock
) -> Family:
    """Trainer, parent, child login and the child's active link."""
    trainer = await create_trainer(db_session, hasher)
    parent = await create_user(db_session, hasher, email="parent@example.com", email_verified=True)
    child = await create_user(db_session, hasher, email="child@example.com")
    profile = await create_player_profile(db_session, parent, is_dependent=True, login_user=child)
    await link_player(db_session, trainer, profile, linked_at=clock.now())
    return Family(trainer, parent, child, profile)


async def test__request__money_creates_pending_row_and_mails_parent(
    builder: ServiceBuilder, family: Family, job_queue: InMemoryJobQueue, clock: FrozenClock
) -> None:
    view = await builder.approvals().request(
        family.child.id, _purchase(family, amount_cents=2500)
    )

    assert view is not None
    assert (view.status, view.currency) == (ApprovalStatus.PENDING, "USD")
    assert view.expires_at == clock.now() + timedelta(hours=48)
    assert [item.job for item in job_queue.sent] == [JobName.NOTIFY_PARENT_APPROVAL_REQUEST]


@mark.parametrize(("flag", "needed"), [(True, True), (False, False)])
async def test__request__tokens_follow_the_child_flag(
    builder: ServiceBuilder, db_session: AsyncSession, family: Family, flag: bool, needed: bool
) -> None:
    async with db_session.begin():
        family.profile.token_spend_requires_approval = flag
        db_session.add(family.profile)

    view = await builder.approvals().request(family.child.id, _purchase(family, token_amount=3))

    assert (view is not None) is needed


async def test__request__repeat_returns_the_open_row(
    builder: ServiceBuilder, family: Family, job_queue: InMemoryJobQueue
) -> None:
    service = builder.approvals()
    first = await service.request(family.child.id, _purchase(family, amount_cents=100))
    second = await service.request(family.child.id, _purchase(family, amount_cents=100))

    assert first is not None and second is not None
    assert first.id == second.id
    assert len(job_queue.sent) == 1
```

Also: not a child login -> `NOT_FOUND`; no active link to `trainer_id` -> `NOT_FOUND`; after `clock.advance(hours=48)` a repeat creates a new row and the old one is `expired`. (Check `tests/fakes/clock.py` for the method name that moves time.)

Run: `uv run pytest tests/integration/test_approval_service.py -q` -> FAIL.

**Step 2: Implement**

`core/ports.py`: add `JobName.NOTIFY_PARENT_APPROVAL_REQUEST = "notify_parent_approval_request"`, `NOTIFY_CHILD_DECISION = "notify_child_decision"`, `NOTIFY_PARENT_SHARE_LINK_BLOCKED = "notify_parent_share_link_blocked"`; templates `APPROVAL_REQUEST`, `CHILD_DECISION`, `SHARE_LINK_BLOCKED` with the matching snake_case values; and:

```python
class PurchaseGateway(Protocol):
    """Epic-02/05 boundary (P4-D2): executes a purchase the parent approved.

    The adapter MUST be idempotent by `approval_id`: the caller's commit can fail after this
    call succeeded. Raise `DomainError(NOT_AVAILABLE)` on failure.
    """

    async def complete(
        self,
        *,
        approval_id: UUID,
        subject_type: str,
        subject_id: UUID,
        amount_cents: int | None,
        token_amount: int | None,
    ) -> None: ...
```

Stub in `stub_gateways.py`:

```python
class UnavailablePurchaseGateway:
    """Until Epic-02/05 exist nothing can be charged, so nothing can be approved."""

    async def complete(
        self,
        *,
        approval_id: UUID,
        subject_type: str,
        subject_id: UUID,
        amount_cents: int | None,
        token_amount: int | None,
    ) -> None:
        raise DomainError(ErrorCode.NOT_AVAILABLE, "Purchases are not available yet.")
```

`tests/fakes/purchases.py`: `FakePurchaseGateway` with `calls: list[UUID]` (approval ids), `error: DomainError | None`, `delay_seconds: float`.

`src/services/approvals.py` (request half):

```python
APPROVAL_TTL = timedelta(hours=48)  # BR-009


@dataclass(frozen=True)
class NewPurchase:
    trainer_id: UUID
    subject_type: str
    subject_id: UUID
    amount_cents: int | None = None
    token_amount: int | None = None


@dataclass(frozen=True)
class ApprovalView:
    id: UUID
    player_profile_id: UUID
    trainer_id: UUID
    subject_type: str
    subject_id: UUID
    amount_cents: int | None
    currency: Literal["USD"] | None
    token_amount: int | None
    status: ApprovalStatus
    requested_at: datetime
    expires_at: datetime
    responded_at: datetime | None
    parent_note: str | None


class ApprovalService:
    def __init__(
        self,
        *,
        uow: UnitOfWork,
        queue: JobQueue,
        approvals: ApprovalRepository,
        idempotency: IdempotencyRepository,
        users: UserRepository,
        players: PlayerRepository,
        purchases: PurchaseGateway,
        audit: AuditService,
        clock: Clock,
    ) -> None: ...  # assign each to self._<name>

    async def request(self, child_user_id: UUID, purchase: NewPurchase) -> ApprovalView | None:
        """Called by Epic-02/05 for a purchase made by a child (they answer 202).

        None means no approval is needed and the caller may charge.
        """
        if (purchase.amount_cents is None) == (purchase.token_amount is None):
            raise ValueError("exactly one of amount_cents and token_amount is required")
        async with self._uow.begin():
            found = await self._players.child_profile(child_user_id)
            if found is None:
                raise _not_found()
            # Parent row first: the same lock order as erasure and decisions.
            await self._lock_active_parent(found.owner_user_id)
            profile = await self._players.get_owned_dependent(
                found.owner_user_id, found.id, for_update=True
            )
            if profile is None:
                raise _not_found()
            if purchase.amount_cents is None and not profile.token_spend_requires_approval:
                return None
            if not await self._is_linked(profile.id, purchase.trainer_id):
                raise _not_found()
            now = self._clock.now()
            existing = await self._approvals.find_pending(
                profile.id, purchase.subject_type, purchase.subject_id
            )
            if existing is not None:
                if existing.expires_at > now:
                    return _to_view(existing, now)
                self._expire(existing, actor_user_id=child_user_id)
                await self._approvals.flush()  # frees the partial unique index
            approval = PurchaseApproval(
                id=uuid7(),
                player_profile_id=profile.id,
                parent_user_id=profile.owner_user_id,
                trainer_id=purchase.trainer_id,
                subject_type=purchase.subject_type,
                subject_id=purchase.subject_id,
                amount_cents=purchase.amount_cents,
                token_amount=purchase.token_amount,
                status=ApprovalStatus.PENDING,
                requested_at=now,
                expires_at=now + APPROVAL_TTL,
            )
            self._approvals.add(approval)
            self._queue.enqueue_after_commit(
                JobName.NOTIFY_PARENT_APPROVAL_REQUEST,
                job_id=f"{JobName.NOTIFY_PARENT_APPROVAL_REQUEST.value}:{approval.id}",
                approval_id=str(approval.id),
            )
            return _to_view(approval, now)

    async def _lock_active_parent(self, parent_id: UUID) -> None:
        parent = await self._users.get_for_update(parent_id)
        if parent is None or parent.status is not UserStatus.ACTIVE:
            raise _not_found()

    async def _is_linked(self, player_id: UUID, trainer_id: UUID) -> bool:
        """Trainer row FOR SHARE: deactivation and erasure wait for this transaction."""
        if not await self._users.lock_active_trainer_for_share(trainer_id):
            return False
        link = await self._players.get_link(trainer_id, player_id, for_update=True)
        return link is not None and link.status is LinkStatus.ACTIVE

    def _expire(self, approval: PurchaseApproval, *, actor_user_id: UUID) -> None:
        approval.status = ApprovalStatus.EXPIRED
        self._audit.record(
            "approval.expired",
            actor_user_id=actor_user_id,
            target_type="purchase_approval",
            target_id=approval.id,
            metadata={"trigger": "lazy"},
        )


def effective_status(approval: PurchaseApproval, now: datetime) -> ApprovalStatus:
    """A list never shows `pending` for a row that approve would reject (R-03)."""
    if approval.status is ApprovalStatus.PENDING and approval.expires_at <= now:
        return ApprovalStatus.EXPIRED
    return approval.status
```

`_to_view(approval, now)` copies the columns, sets `currency="USD"` when `amount_cents` is not None, and `status=effective_status(approval, now)`. `_not_found()` as in the other services.

`PlayerRepository` needs one method:

```python
    async def child_profile(self, login_user_id: UUID) -> PlayerProfile | None:
        result = await self._session.execute(
            select(PlayerProfile).where(
                PlayerProfile.login_user_id == login_user_id, PlayerProfile.is_active.is_(True)
            )
        )
        return result.scalar_one_or_none()
```

Wiring: add `purchases: PurchaseGateway` to `ServiceDeps` and `AppState` (and `service_deps()`), pass `UnavailablePurchaseGateway()` in `lifespan.py`, `FakePurchaseGateway` via a `purchases` fixture in both test conftests.

**Step 3:** tests PASS. **Step 4:** `git commit -m "feat(approvals): add approval requests behind the purchase port (TASK-001 P4)"`

---

### Task 4: Approve, deny, list

**Files:**
- Modify: `src/services/approvals.py`
- Test: `tests/integration/test_approval_service.py`, `tests/integration/test_approval_races.py` (new)

**Step 1: Failing tests** (one per rule, all using a `pending` fixture built through `request`):

| Test | Expectation |
|:---|:---|
| `approve__calls_gateway_once_and_stamps_row` | `approved`, `responded_at == clock.now()`, `purchases.calls == [id]`, audit `approval.approved` |
| `approve__gateway_failure_leaves_row_pending_and_key_reusable` | `NOT_AVAILABLE`; row `pending`; same key succeeds after the fake recovers |
| `approve__gateway_timeout_is_502` | monkeypatch `src.services.approvals._GATEWAY_TIMEOUT_SECONDS` to 0.01 |
| `approve__same_key_replays_without_second_call` | equal `ApprovalView`, one gateway call |
| `approve__same_key_other_body_or_approval_is_reused_error` | `IDEMPOTENCY_KEY_REUSED` |
| `decide__other_parent_is_not_found` | `NOT_FOUND` |
| `decide__decided_row_is_not_pending` | `APPROVAL_NOT_PENDING` with a new key |
| `decide__at_expiry_boundary_commits_the_flip` | `APPROVAL_NOT_PENDING`; row is `expired` afterwards; exactly one `approval.expired` audit row after two calls |
| `approve__ended_link_is_invalid_state_but_deny_works` | `INVALID_STATE_TRANSITION`, then `denied` |
| `deny__stores_note_and_mails_child` | `parent_note`; job `NOTIFY_CHILD_DECISION` |

Race test, modelled on `tests/integration/test_child_login_races.py` (copy its session-factory and `clean_committed_data` fixtures):

```python
async def test__approve__ten_parallel_calls_have_one_effect(
    committed_family: PendingApproval, builder_factory: BuilderFactory, purchases: FakePurchaseGateway
) -> None:
    async def approve(number: int) -> ApprovalView | DomainError:
        async with builder_factory() as builder:
            try:
                return await builder.approvals().approve(
                    committed_family.parent_id,
                    committed_family.approval_id,
                    idempotency_key=f"key-{number}",
                )
            except DomainError as exc:
                return exc

    results = await gather(*(approve(number) for number in range(10)))

    assert sum(isinstance(item, ApprovalView) for item in results) == 1
    assert {item.code for item in results if isinstance(item, DomainError)} == {
        ErrorCode.APPROVAL_NOT_PENDING
    }
    assert purchases.calls == [committed_family.approval_id]
```

Run -> FAIL (`approve` missing).

**Step 2: Implement** (public methods after `request`):

```python
_GATEWAY_TIMEOUT_SECONDS = 5.0  # the parent row is locked while the gateway runs


    async def list_approvals(
        self, parent_id: UUID, status: ApprovalStatus, page: PageRequest
    ) -> tuple[list[ApprovalView], str | None]:
        now = self._clock.now()
        async with self._uow.begin():
            rows = await self._approvals.list_for_parent(parent_id, status, page, now=now)
        items, next_cursor = build_page(
            rows, page.limit, key=lambda row: Cursor(row.created_at, row.id)
        )
        return [_to_view(row, now) for row in items], next_cursor

    async def approve(
        self,
        parent_id: UUID,
        approval_id: UUID,
        *,
        idempotency_key: str,
        act_user_id: UUID | None = None,
        ctx: RequestContext | None = None,
    ) -> ApprovalView:
        return await self._decide(
            parent_id, approval_id, ApprovalStatus.APPROVED, None, idempotency_key, act_user_id, ctx
        )

    async def deny(
        self,
        parent_id: UUID,
        approval_id: UUID,
        *,
        parent_note: str | None,
        idempotency_key: str,
        act_user_id: UUID | None = None,
        ctx: RequestContext | None = None,
    ) -> ApprovalView:
        return await self._decide(
            parent_id, approval_id, ApprovalStatus.DENIED, parent_note, idempotency_key,
            act_user_id, ctx,
        )

    async def _decide(
        self,
        parent_id: UUID,
        approval_id: UUID,
        decision: ApprovalStatus,
        parent_note: str | None,
        key: str,
        act_user_id: UUID | None,
        ctx: RequestContext | None,
    ) -> ApprovalView:
        endpoint = f"POST /me/approvals/{approval_id}/{_ACTIONS[decision]}"
        request_hash = sha256(dumps([endpoint, parent_note]).encode()).hexdigest()
        # Commit-then-raise (R-03): raising inside the block would undo the lazy expiry.
        async with self._uow.begin():
            view = await self._apply(
                parent_id, approval_id, decision, parent_note, key, endpoint, request_hash,
                act_user_id, ctx,
            )
        if view is None:
            raise DomainError(ErrorCode.APPROVAL_NOT_PENDING, "This request is no longer pending.")
        return view

    async def _apply(...same parameters...) -> ApprovalView | None:
        await self._lock_active_parent(parent_id)
        now = self._clock.now()
        previous = await self._idempotency.reserve(parent_id, key, endpoint, request_hash, now=now)
        if previous is not None:
            if previous.request_hash != request_hash or previous.response_body is None:
                raise DomainError(
                    ErrorCode.IDEMPOTENCY_KEY_REUSED, "Idempotency-Key was used for another request."
                )
            return _from_payload(previous.response_body)
        approval = await self._approvals.get_for_update(parent_id, approval_id)
        if approval is None:
            raise _not_found()  # rollback also removes the reservation
        if effective_status(approval, now) is not ApprovalStatus.PENDING:
            if approval.status is ApprovalStatus.PENDING:
                self._expire(approval, actor_user_id=parent_id)
            await self._idempotency.release(parent_id, key)
            return None
        if decision is ApprovalStatus.APPROVED:
            await self._complete_purchase(approval)
        else:
            approval.parent_note = parent_note
            self._queue.enqueue_after_commit(
                JobName.NOTIFY_CHILD_DECISION,
                job_id=f"{JobName.NOTIFY_CHILD_DECISION.value}:{approval.id}",
                approval_id=str(approval.id),
            )
        approval.status = decision
        approval.responded_at = now
        self._audit.record(
            f"approval.{decision.value}",
            actor_user_id=parent_id,
            act_user_id=act_user_id,
            target_type="purchase_approval",
            target_id=approval.id,
            ctx=ctx,
        )
        view = _to_view(approval, now)
        await self._idempotency.complete(
            parent_id, key, status=HTTPStatus.OK.value, body=_to_payload(view)
        )
        return view

    async def _complete_purchase(self, approval: PurchaseApproval) -> None:
        profile = await self._players.get_owned_dependent(
            approval.parent_user_id, approval.player_profile_id
        )
        if profile is None or not await self._is_linked(profile.id, approval.trainer_id):
            raise DomainError(
                ErrorCode.INVALID_STATE_TRANSITION, "The player is no longer with this trainer."
            )
        try:
            async with timeout(_GATEWAY_TIMEOUT_SECONDS):
                await self._purchases.complete(
                    approval_id=approval.id,
                    subject_type=approval.subject_type,
                    subject_id=approval.subject_id,
                    amount_cents=approval.amount_cents,
                    token_amount=approval.token_amount,
                )
        except TimeoutError as exc:
            raise DomainError(ErrorCode.NOT_AVAILABLE, "Purchase service did not respond.") from exc
```

`_ACTIONS = {ApprovalStatus.APPROVED: "approve", ApprovalStatus.DENIED: "deny"}`. `_to_payload`/`_from_payload` convert `ApprovalView` to and from a flat JSON dict (`str(uuid)`, `isoformat()`, enum value; `None` stays `None`); add a unit round-trip test `tests/unit/test_approval_payload.py`.

**Step 3:** tests PASS. **Step 4:** `git commit -m "feat(approvals): add idempotent approve and deny with lazy expiry (TASK-001 P4)"`

---

### Task 5: Routes and the parent-only guard

**Files:**
- Modify: `src/api/deps.py`, `src/api/providers.py` (`get_approval_service`), `src/api/v1/router.py`, `tests/e2e/test_permission_matrix.py`
- Create: `src/api/v1/me/approvals.py`, `src/api/v1/me/approval_schemas.py`, `tests/e2e/test_approval_routes.py`

**Step 1: Failing tests.** Matrix rows (add `_APPROVAL = f"/me/approvals/{_MISSING}"`). The POST rows need the header: give `Row` a `headers: dict[str, str] = field(default_factory=dict)` and merge it into the request.

```python
    Row(HTTPMethod.GET, "/me/approvals", _NO, _NO, _OK, _NO, _NO),
    Row(HTTPMethod.POST, f"{_APPROVAL}/approve", _NO, _NO, _GONE, _NO, _NO, headers=_KEY),
    Row(HTTPMethod.POST, f"{_APPROVAL}/deny", _NO, _NO, _GONE, _NO, _NO, {}, headers=_KEY),
```

The matrix's 403 assertion expects `CHILD_FORBIDDEN` for a child whenever the `player` column is not `403`. These rows satisfy that.

E2E: list shows the pending row; approve returns 200 `approved`; missing `Idempotency-Key` -> `422 VALIDATION_ERROR`; impersonated parent can approve and the audit row carries `act_user_id` (R-01); replay returns the identical body.

**Step 2: Implement**

`api/deps.py`:

```python
_require_player = require_role(Role.PLAYER)


async def require_parent(
    principal: Annotated[Principal, Depends(_require_player)], session: SessionDep
) -> Principal:
    """Purchases and payment methods are closed to child logins (FR-036).

    Epic-05 routes must use this dependency too.
    """
    async with session.begin():
        is_child = await PlayerRepository(session).is_child_login(principal.user_id)
    if is_child:
        raise DomainError(ErrorCode.CHILD_FORBIDDEN, "Child accounts cannot do this.")
    return principal
```

`approval_schemas.py`: `ApprovalResponse(BaseModel)` with `ConfigDict(from_attributes=True)` and exactly the `ApprovalView` fields; `DenyApprovalRequest(StrictRequest)`: `parent_note: str | None = Field(default=None, max_length=500)`.

`me/approvals.py`:

```python
router = APIRouter(prefix="/me/approvals", tags=["approvals"])

_ParentDep = Annotated[Principal, Depends(require_parent)]
_ServiceDep = Annotated[ApprovalService, Depends(get_approval_service)]
_IdempotencyKey = Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=200)]
_DECISION_ERRORS = error_responses(
    ErrorCode.UNAUTHENTICATED,
    ErrorCode.FORBIDDEN,
    ErrorCode.CHILD_FORBIDDEN,
    ErrorCode.NOT_FOUND,
    ErrorCode.APPROVAL_NOT_PENDING,
    ErrorCode.INVALID_STATE_TRANSITION,
    ErrorCode.IDEMPOTENCY_KEY_REUSED,
    ErrorCode.VALIDATION_ERROR,
    ErrorCode.NOT_AVAILABLE,
)


@router.get(
    "",
    response_model=CursorPage[ApprovalResponse],
    summary="Purchases waiting for me",
    operation_id="approvals_list",
    responses=error_responses(
        ErrorCode.UNAUTHENTICATED, ErrorCode.FORBIDDEN, ErrorCode.CHILD_FORBIDDEN
    ),
)
async def list_approvals(
    principal: _ParentDep,
    service: _ServiceDep,
    page: PageDep,
    status: ApprovalStatus = ApprovalStatus.PENDING,
) -> CursorPage[ApprovalResponse]:
    views, next_cursor = await service.list_approvals(principal.user_id, status, page)
    return CursorPage(
        items=[ApprovalResponse.model_validate(view) for view in views], next_cursor=next_cursor
    )


@router.post(
    "/{approval_id}/approve",
    response_model=ApprovalResponse,
    summary="Approve a purchase",
    operation_id="approvals_approve",
    responses=_DECISION_ERRORS,
)
async def approve(
    approval_id: UUID,
    idempotency_key: _IdempotencyKey,
    principal: _ParentDep,
    ctx: RequestContextDep,
    service: _ServiceDep,
) -> ApprovalResponse:
    view = await service.approve(
        principal.user_id,
        approval_id,
        idempotency_key=idempotency_key,
        act_user_id=principal.act,
        ctx=ctx,
    )
    return ApprovalResponse.model_validate(view)
```

`deny` is the same with `body: DenyApprovalRequest` and `parent_note=body.parent_note`. Register the router in `v1/router.py`.

**Step 3:** `uv run pytest tests/e2e/test_approval_routes.py tests/e2e/test_permission_matrix.py tests/unit/test_route_guards.py -q` -> PASS.
**Step 4:** `git commit -m "feat(api): add parent approval routes (TASK-001 P4)"`

---

### Task 6: Jobs, crons and GDPR

**Files:**
- Modify: `src/jobs/identity_jobs.py`, `src/jobs/worker.py`, `src/repositories/erasure.py`, `src/services/erasure.py`
- Test: `tests/integration/test_identity_jobs.py`, `tests/e2e/test_admin_erasure.py`

**Step 1: Failing tests**

- `notify_parent_approval_request` mails the parent with link `{frontend}/approvals`; skips when the row is not effectively pending.
- `notify_child_decision` mails the child's real address; skips a `child+...@users.invalid` address.
- `expire_purchase_approvals` flips due rows, writes one audit row each with `trigger=sweeper`; a second run writes nothing.
- `purge_idempotency_keys` deletes rows older than 24 h and keeps newer ones.
- After parent erasure: pending approvals are `expired`, every `parent_note` is `NULL`, no `idempotency_keys` row of the parent remains.

**Step 2: Implement** (follow the shape of `send_welcome_email`: read state in a short transaction, send outside it, `_retry_or_give_up` on `EmailDeliveryError`)

```python
_IDEMPOTENCY_RETENTION = timedelta(hours=24)  # P4-D6


async def notify_parent_approval_request(ctx: Mapping[str, Any], *, approval_id: str) -> None:
    clock: Clock = ctx["clock"]
    session_factory: SessionFactory = ctx["session_factory"]
    async with session_factory() as session, session.begin():
        approval = await ApprovalRepository(session).get(UUID(approval_id))
        recipient = None
        if approval and effective_status(approval, clock.now()) is ApprovalStatus.PENDING:
            recipient = await _active_email(session, approval.parent_user_id)
    await _send_notice(ctx, recipient, EmailTemplate.APPROVAL_REQUEST, "approvals", approval_id)


async def notify_child_decision(ctx: Mapping[str, Any], *, approval_id: str) -> None:
    session_factory: SessionFactory = ctx["session_factory"]
    async with session_factory() as session, session.begin():
        approval = await ApprovalRepository(session).get(UUID(approval_id))
        recipient = None
        if approval is not None:
            profile = await PlayerRepository(session).get_profile(approval.player_profile_id)
            if profile is not None and profile.login_user_id is not None:
                recipient = await _active_email(session, profile.login_user_id)
    await _send_notice(ctx, recipient, EmailTemplate.CHILD_DECISION, "approvals", approval_id)


async def expire_purchase_approvals(ctx: Mapping[str, Any]) -> None:
    """Cron every 5 min. Cleanup only: decisions already treat the row as expired (R-03)."""
    clock: Clock = ctx["clock"]
    session_factory: SessionFactory = ctx["session_factory"]
    while True:
        async with session_factory() as session, session.begin():
            flipped = await ApprovalRepository(session).expire_due(clock.now(), _SWEEP_BATCH)
            audit = AuditService(AuditRepository(session), clock)
            for approval_id in flipped:
                audit.record(
                    "approval.expired",
                    actor_user_id=None,
                    target_type="purchase_approval",
                    target_id=approval_id,
                    metadata={"trigger": "sweeper"},
                )
        if len(flipped) < _SWEEP_BATCH:
            return


async def purge_idempotency_keys(ctx: Mapping[str, Any]) -> None:
    clock: Clock = ctx["clock"]
    session_factory: SessionFactory = ctx["session_factory"]
    while True:
        async with session_factory() as session, session.begin():
            deleted = await IdempotencyRepository(session).delete_older_than(
                clock.now() - _IDEMPOTENCY_RETENTION, _PURGE_BATCH
            )
        if deleted < _PURGE_BATCH:
            return


async def _active_email(session: AsyncSession, user_id: UUID) -> str | None:
    user = await UserRepository(session).get_by_id(user_id)
    if user is None or user.status is not UserStatus.ACTIVE or is_synthetic_email(user.email):
        return None
    return user.email


async def _send_notice(
    ctx: Mapping[str, Any],
    recipient: str | None,
    template: EmailTemplate,
    path: str,
    subject_id: str,
) -> None:
    """Notices carry no secret: the link points at a signed-in page."""
    settings: Settings = ctx["settings"]
    sender: EmailSender = ctx["email_sender"]
    if recipient is None:
        _logger.info("job.skipped", subject_id=subject_id)
        return
    try:
        await sender.send(to=recipient, template=template, link=f"{settings.frontend_base_url}/{path}")
    except EmailDeliveryError as exc:
        _retry_or_give_up(ctx, exc, subject_id=subject_id)
```

Add `ApprovalRepository.get(approval_id)` (`session.get`). In `worker.py` add the two job functions, `cron(expire_purchase_approvals, minute=_EVERY_FIVE_MINUTES)` and `cron(purge_idempotency_keys, hour=_NIGHTLY_HOUR, minute=30)`.

`ErasureRepository`:

```python
    async def scrub_approvals(self, user_ids: list[UUID]) -> None:
        theirs = PurchaseApproval.parent_user_id.in_(user_ids)
        await self._session.execute(
            update(PurchaseApproval)
            .where(theirs, PurchaseApproval.status == ApprovalStatus.PENDING)
            .values(status=ApprovalStatus.EXPIRED)
            .execution_options(synchronize_session=False)
        )
        await self._session.execute(
            update(PurchaseApproval)
            .where(theirs)
            .values(parent_note=None)
            .execution_options(synchronize_session=False)
        )
        await self._session.execute(
            delete(IdempotencyKey).where(IdempotencyKey.principal_id.in_(user_ids))
        )
```

Call it from `ErasureService.erase` next to `scrub_reasons`.

**Step 3:** tests PASS. **Step 4:** `git commit -m "feat(jobs): approval emails, expiry sweeper and erasure scrub (TASK-001 P4)"`

---

# Phase B: Child login restrictions

### Task 7: Tell the parent when a child tries a share link

**Files:**
- Modify: `src/core/rate_limit.py`, `src/services/registration.py`, `src/services/factory.py`, `src/jobs/identity_jobs.py`, `src/jobs/worker.py`
- Test: `tests/integration/test_registration_service.py`, `tests/integration/test_identity_jobs.py`

**Step 1: Failing tests**

```python
async def test__redeem__child_is_refused_and_parent_notice_is_queued_once_a_day(
    builder: ServiceBuilder,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    job_queue: InMemoryJobQueue,
) -> None:
    child, link = await _child_and_link(db_session, hasher)

    for _ in range(2):
        with raises(DomainError) as refused:
            await builder.registration().redeem(
                link.code, user_id=child.id, player_profile_ids=[], ctx=make_ctx()
            )
        assert refused.value.code is ErrorCode.CHILD_CANNOT_REDEEM

    assert [item.job for item in job_queue.sent] == [JobName.NOTIFY_PARENT_SHARE_LINK_BLOCKED]
```

Plus: an unknown code still raises `CHILD_CANNOT_REDEEM` and queues nothing (P4-D7); the job mails the parent and no one else.

Run -> FAIL (empty `job_queue.sent`).

**Step 2: Implement**

`rate_limit.py`: `SHARE_BLOCKED_NOTICE_PER_CHILD = RateRule("share_blocked_notice", 1, 86400)  # P4-D7`.

`RegistrationService` takes `limiter: RateLimiter`. The exception currently rolls the transaction back, which discards queued jobs, so queue in a **second** transaction after the refusal:

```python
    # in redeem(): wrap the existing `async with self._uow.begin():` block
        try:
            async with self._uow.begin():
                ...  # unchanged
        except DomainError as exc:
            if exc.code is ErrorCode.CHILD_CANNOT_REDEEM:
                await self._notify_parent_of_blocked_link(code, user_id)
            raise

    async def _notify_parent_of_blocked_link(self, code: str, child_user_id: UUID) -> None:
        """Best effort and throttled: the child must not be able to flood the parent."""
        try:
            await self._limiter.hit(SHARE_BLOCKED_NOTICE_PER_CHILD, str(child_user_id))
        except DomainError:
            return
        except RedisError:
            _logger.warning("share_link.notice_skipped")
            return
        async with self._uow.begin():
            if await self._links.find_redeemable(code, now=self._clock.now()) is None:
                return
            self._queue.enqueue_after_commit(
                JobName.NOTIFY_PARENT_SHARE_LINK_BLOCKED,
                job_id=f"{JobName.NOTIFY_PARENT_SHARE_LINK_BLOCKED.value}:{child_user_id}",
                child_user_id=str(child_user_id),
            )
```

Changed after review: the snippet above let a garbage code consume the daily slot. The implementation looks up the link before the limiter, notifies only for `player_static` links, skips impersonated attempts and tolerates database errors (see `RegistrationService`).

Job:

```python
async def notify_parent_share_link_blocked(
    ctx: Mapping[str, Any], *, child_user_id: str
) -> None:
    session_factory: SessionFactory = ctx["session_factory"]
    async with session_factory() as session, session.begin():
        profile = await PlayerRepository(session).child_profile(UUID(child_user_id))
        recipient = await _active_email(session, profile.owner_user_id) if profile else None
    await _send_notice(ctx, recipient, EmailTemplate.SHARE_LINK_BLOCKED, "players", child_user_id)
```

**Step 3:** `uv run pytest -q` -> PASS (existing `test__register` child cases stay green).
**Step 4:** `git commit -m "feat(children): notify the parent of a blocked share link (TASK-001 P4)"`

---

# Phase C: Branding

### Task 8: SVG sanitiser and image checks

**Files:**
- Create: `src/core/svg.py`, `src/core/images.py`, `tests/unit/test_svg.py`
- Modify: `src/services/avatars.py` (use `core/images.py`), `pyproject.toml` / `uv.lock`

**Step 1:** `uv add defusedxml && uv add --dev types-defusedxml`. Both are new dependencies: run `pip-audit` (NFR-008).

**Step 2: Failing tests**

```python
_NS = 'xmlns="http://www.w3.org/2000/svg" xmlns:x="http://www.w3.org/1999/xlink"'


@mark.parametrize(
    ("body", "forbidden"),
    [
        ("<script>alert(1)</script>", b"script"),
        ('<rect onclick="a()"/>', b"onclick"),
        ("<foreignObject/>", b"foreignObject"),
        ('<use href="javascript:a()"/>', b"javascript"),
        ('<use x:href="http://evil.test/x.svg#a"/>', b"evil"),
        ('<rect fill="url(http://evil.test/x)"/>', b"evil"),
        ("<style>@import 'x';</style>", b"import"),
        ('<rect style="fill:url(x)"/>', b"style"),
    ],
)
def test__sanitise_svg__strips_active_content(body: str, forbidden: bytes) -> None:
    assert forbidden not in sanitise_svg(f"<svg {_NS}>{body}</svg>".encode())


def test__sanitise_svg__keeps_local_references() -> None:
    cleaned = sanitise_svg(f'<svg {_NS}><rect fill="url(#g)"/><use href="#g"/></svg>'.encode())

    assert b'fill="url(#g)"' in cleaned and b'href="#g"' in cleaned


@mark.parametrize(
    "document",
    [
        b'<!DOCTYPE svg [<!ENTITY a "b">]><svg xmlns="http://www.w3.org/2000/svg">&a;</svg>',
        b"<html/>",
        b"\x00\x01",
        b'<?xml version="1.0" encoding="nope"?><svg/>',
        f"<svg {_NS}>{'<g>' * 200}{'</g>' * 200}</svg>".encode(),
    ],
)
def test__sanitise_svg__rejects_unfixable_documents(document: bytes) -> None:
    with raises(UnsafeSvgError):
        sanitise_svg(document)
```

**Step 3: Implement** `src/core/svg.py` (this logic was executed against the cases above while planning):

```python
"""Allowlist SVG sanitiser (SEC-03). Anything not listed here is removed."""

from re import IGNORECASE
from re import compile as compile_pattern
from xml.etree.ElementTree import Element, ParseError, register_namespace, tostring

from defusedxml import DefusedXmlException
from defusedxml.ElementTree import fromstring

_SVG_NS = "http://www.w3.org/2000/svg"
_XLINK_HREF = "{http://www.w3.org/1999/xlink}href"
_MAX_DEPTH = 64
_ELEMENTS = frozenset(
    {
        "svg", "g", "defs", "title", "desc", "symbol", "use", "path", "rect", "circle",
        "ellipse", "line", "polyline", "polygon", "text", "tspan", "linearGradient",
        "radialGradient", "stop", "clipPath", "mask",
    }
)
_ATTRIBUTES = frozenset(
    {
        "id", "d", "x", "y", "x1", "y1", "x2", "y2", "cx", "cy", "r", "rx", "ry", "fx", "fy",
        "dx", "dy", "width", "height", "viewBox", "preserveAspectRatio", "points", "transform",
        "fill", "fill-rule", "fill-opacity", "stroke", "stroke-width", "stroke-linecap",
        "stroke-linejoin", "stroke-miterlimit", "stroke-dasharray", "stroke-dashoffset",
        "stroke-opacity", "opacity", "offset", "stop-color", "stop-opacity",
        "gradientUnits", "gradientTransform", "spreadMethod", "clip-path", "clip-rule",
        "clipPathUnits", "mask", "maskUnits", "font-family", "font-size", "font-weight",
        "text-anchor", "version",
    }
)
_LOCAL_REFERENCE = compile_pattern(r"#[A-Za-z_][\w.-]*")
_LOCAL_URL = compile_pattern(r"url\(#[A-Za-z_][\w.-]*\)", IGNORECASE)


class UnsafeSvgError(Exception):
    """The document cannot be made safe: not XML, has a DTD, not an SVG, or too deep."""


def sanitise_svg(data: bytes) -> bytes:
    try:
        root = fromstring(data, forbid_dtd=True)
    except (ParseError, DefusedXmlException, ValueError, LookupError) as exc:
        raise UnsafeSvgError("unparseable") from exc
    if root.tag != f"{{{_SVG_NS}}}svg":
        raise UnsafeSvgError("not an svg document")
    _clean(root, depth=0)
    register_namespace("", _SVG_NS)
    return tostring(root, encoding="utf-8")


def _clean(element: Element, *, depth: int) -> None:
    if depth > _MAX_DEPTH:
        raise UnsafeSvgError("nesting too deep")
    for name, raw in list(element.attrib.items()):
        if not _is_safe_attribute(name, raw):
            del element.attrib[name]
    for child in list(element):
        namespace, _, local = child.tag.rpartition("}")
        if namespace == f"{{{_SVG_NS}" and local in _ELEMENTS:
            _clean(child, depth=depth + 1)
        else:
            element.remove(child)


def _is_safe_attribute(name: str, raw: str) -> bool:
    if name in ("href", _XLINK_HREF):
        return _LOCAL_REFERENCE.fullmatch(raw) is not None
    if name not in _ATTRIBUTES or "\\" in raw:  # CSS escapes can spell url() without the letters
        return False
    lowered = raw.lower()
    if "url" in lowered and "(" in lowered:
        return _LOCAL_URL.fullmatch(raw) is not None
    return True
```

`src/core/images.py`:

```python
def matches_magic(head: bytes, extension: str) -> bool:
    """Magic bytes of the raster types this service accepts."""
    match extension:
        case "jpg":
            return head.startswith(b"\xff\xd8\xff")
        case "png":
            return head.startswith(b"\x89PNG\r\n\x1a\n")
        case "webp":
            return head.startswith(b"RIFF") and head[8:12] == b"WEBP"
        case _:
            return False
```

In `avatars.py`, `_is_acceptable` becomes `stored.size_bytes <= MAX_AVATAR_BYTES and matches_magic(stored.head, extension)`.

**Step 4:** tests PASS. **Step 5:** `git commit -m "feat(core): add SVG sanitiser and shared image checks (TASK-001 P4)"`

---

### Task 9: Storage port additions and `BrandingService`

**Files:**
- Modify: `src/core/ports.py`, `src/integrations/stub_gateways.py`, `tests/fakes/storage.py`, `src/services/avatars.py`, `tests/integration/test_avatar_service.py`, `src/services/factory.py`, `src/services/erasure.py`
- Create: `src/services/storage_calls.py`, `src/services/branding.py`, `tests/integration/test_branding_service.py`

**Step 1: Refactor first (no behaviour change).** Move `_STORAGE_TIMEOUT_SECONDS`, `_storage_call` (as `storage_call`) and `AvatarService._discard` (as `discard_object(storage, key)`) to `services/storage_calls.py`. Rename the log events to `storage.failed` / `storage.delete_failed`. Update `_TIMEOUT_CONSTANT` in `test_avatar_service.py` to `src.services.storage_calls._STORAGE_TIMEOUT_SECONDS`. Run `uv run pytest -q -k avatar` -> PASS. Commit `refactor(storage): share storage call helpers (TASK-001 P4)`.

**Step 2: Port additions** to `ObjectStorage`:

```python
    async def read(self, key: str, *, max_bytes: int) -> bytes | None:
        """Whole object, never more than `max_bytes`. None when missing."""
        ...

    async def write(self, key: str, data: bytes, *, content_type: str) -> None:
        """Server-side publish of validated bytes. Keys under `uploads/` are never public."""
        ...
```

`UnconfiguredObjectStorage` raises `_not_available()` for both. `InMemoryObjectStorage`: `read` returns `self.objects.get(key)[:max_bytes]` or `None`; `write` stores the bytes.

**Step 3: Failing tests**

| Test | Expectation |
|:---|:---|
| `update__changes_only_sent_fields_and_clears_null` | colours set, `website=None` cleared, others untouched, audit `trainer.branding_updated` with `metadata={"fields": "..."}` |
| `confirm_logo__publishes_validated_png` | `logo_key == "logos/{tid}/{hex}.png"`, upload object deleted, previous logo deleted |
| `confirm_logo__stores_sanitised_svg` | published bytes contain no `script` |
| `confirm_logo__rejects_wrong_magic_oversize_infected_unsafe` | `UPLOAD_REJECTED`, upload deleted, `logo_key` unchanged |
| `confirm_logo__foreign_prefix_is_not_found` | `NOT_FOUND` |
| `confirm_logo__retry_returns_same_result` | second call succeeds |
| `public_branding__is_cached_and_invalidated_on_update` | change the row directly -> old value; `update` -> new value |
| `public_branding__inactive_trainer_or_unknown_slug` | `NOT_FOUND` |
| erasure of a trainer | branding fields `NULL`, cache key of the old slug gone |

**Step 4: Implement** `services/branding.py`:

```python
MAX_LOGO_BYTES = 2 * 1024 * 1024
_UPLOAD_TTL = timedelta(minutes=10)
_CACHE_SECONDS = 300
_EXTENSIONS = {"image/png": "png", "image/svg+xml": "svg", "image/webp": "webp"}
_CONTENT_TYPES = {extension: content_type for content_type, extension in _EXTENSIONS.items()}
_OBJECT_NAME = compile_pattern(r"[0-9a-f]{32}\.(png|svg|webp)")
_EDITABLE = frozenset(
    {"business_name", "primary_colour", "secondary_colour", "address", "website", "description"}
)


@dataclass(frozen=True)
class BrandingView:
    business_name: str
    slug: str
    logo_url: str | None
    primary_colour: str | None
    secondary_colour: str | None
    address: str | None
    website: str | None
    description: str | None


class BrandingService:
    # __init__(*, uow, branding: BrandingRepository, users, storage, redis, audit)

    async def get(self, trainer_id: UUID) -> BrandingView:
        async with self._uow.begin():
            return self._view(await self._profile(trainer_id))

    async def update(
        self,
        trainer_id: UUID,
        changes: Mapping[str, str | None],
        *,
        act_user_id: UUID | None = None,
    ) -> BrandingView:
        """`changes` is `model_dump(exclude_unset=True)` of the request."""
        async with self._uow.begin():
            profile = await self._locked(trainer_id)
            changed = sorted(name for name in changes if name in _EDITABLE)
            for name in changed:
                setattr(profile, name, changes[name])
            if changed:
                self._record(trainer_id, changed, act_user_id)
            view = self._view(profile)
        await self.forget_public(view.slug)
        return view

    async def start_logo_upload(
        self, trainer_id: UUID, content_type: str, size_bytes: int
    ) -> LogoUpload:
        object_key = f"uploads/logos/{trainer_id}/{uuid4().hex}.{_EXTENSIONS[content_type]}"
        async with storage_call():
            presigned = await self._storage.presign_upload(
                key=object_key,
                content_type=content_type,
                size_bytes=size_bytes,
                expires_in=_UPLOAD_TTL,
            )
        return LogoUpload(object_key, presigned)

    async def confirm_logo(
        self, trainer_id: UUID, object_key: str, *, act_user_id: UUID | None = None
    ) -> BrandingView:
        """Validated bytes are written to a public key; the upload itself is never served."""
        extension = _extension_of(trainer_id, object_key)
        published_key = object_key.removeprefix("uploads/")
        async with self._uow.begin():
            current = await self._profile(trainer_id)
        if current.logo_key == published_key:
            return self._view(current)  # retry of a confirmed upload
        key_before_checks = current.logo_key
        data = await self._validated_bytes(object_key, extension)
        async with storage_call():
            await self._storage.write(published_key, data, content_type=_CONTENT_TYPES[extension])
        async with self._uow.begin():
            profile = await self._locked(trainer_id)
            if profile.logo_key not in (key_before_checks, published_key):
                raise DomainError(
                    ErrorCode.INVALID_STATE_TRANSITION, "The logo changed during this request."
                )
            profile.logo_key = published_key
            self._record(trainer_id, ["logo_key"], act_user_id)
            view = self._view(profile)
        await discard_object(self._storage, object_key)
        if key_before_checks is not None:
            await discard_object(self._storage, key_before_checks)
        await self.forget_public(view.slug)
        return view

    async def public_branding(self, slug: str) -> PublicBrandingView:
        cached = await self._cached(slug)
        if cached is not None:
            return cached
        async with self._uow.begin():
            profile = await self._branding.active_by_slug(slug)
        if profile is None:
            raise _not_found()  # misses are not cached
        view = PublicBrandingView(
            profile.business_name,
            self._logo_url(profile.logo_key),
            profile.primary_colour,
            profile.secondary_colour,
        )
        await self._store(slug, view)
        return view

    async def forget_public(self, slug: str) -> None:
        """Best effort: the 300 s TTL bounds staleness."""
        try:
            await self._redis.delete(_cache_key(slug))
        except RedisError:
            _logger.warning("branding.invalidate_failed", slug=slug)

    async def _validated_bytes(self, object_key: str, extension: str) -> bytes:
        async with storage_call():
            stored = await self._storage.describe(object_key)
        if stored is None:
            raise _not_found()
        data: bytes | None = None
        if stored.size_bytes <= MAX_LOGO_BYTES:
            async with storage_call():
                is_clean = await self._storage.scan(object_key)
                data = await self._storage.read(object_key, max_bytes=MAX_LOGO_BYTES)
            if not is_clean:
                data = None
        if data is not None:
            data = await _checked(data, extension)
        if data is None:
            await discard_object(self._storage, object_key)
            raise DomainError(ErrorCode.UPLOAD_REJECTED, "The uploaded file was rejected.")
        return data

    async def _locked(self, trainer_id: UUID) -> TrainerProfile:
        """Trainer user FOR SHARE first: erasure takes that row FOR UPDATE (R-02)."""
        if not await self._users.lock_active_trainer_for_share(trainer_id):
            raise _not_found()
        profile = await self._branding.get_for_update(trainer_id)
        if profile is None:
            raise _not_found()
        return profile


async def _checked(data: bytes, extension: str) -> bytes | None:
    if extension != "svg":
        return data if matches_magic(data[:16], extension) else None
    try:
        return await to_thread.run_sync(sanitise_svg, data)  # up to 2 MiB of XML, CPU bound
    except UnsafeSvgError:
        return None
```

Remaining small pieces, written in the same style:

- `LogoUpload(object_key, presigned)` and `PublicBrandingView(business_name, logo_url, primary_colour, secondary_colour)` dataclasses.
- `_profile` (plain get or 404), `_view`, `_logo_url` (as in `contexts.py`), `_record` (`audit.record("trainer.branding_updated", actor_user_id=trainer_id, act_user_id=..., target_type="trainer", target_id=trainer_id, metadata={"fields": ",".join(changed)})`).
- `_cache_key(slug) = f"public_branding:{slug}"`; `_cached`/`_store` use `redis.get` and `redis.set(..., ex=_CACHE_SECONDS)` with `json.dumps(asdict(view))`; both swallow `RedisError` with a warning and fall back to the database.
- `_extension_of`: copy the logic from `avatars.py` with prefix `uploads/logos/{trainer_id}/`.
- `repositories/branding.py`: `get`, `get_for_update` (`with_for_update`, `populate_existing`), and `active_by_slug` (join `User` on `status = active`).

Erasure (`_anonymise_roles`, trainer branch): read `old_slug = trainer.slug` before overwriting, set the five new fields to `None`, and after commit `await redis_delete(f"public_branding:{old_slug}")`. Inject it as a callable `forget_public_branding: Callable[[str], Awaitable[None]]` (= `BrandingService.forget_public`) so `ErasureService` does not depend on the whole service.

**Step 5:** tests PASS. **Step 6:** `git commit -m "feat(branding): add branding service with validated logo publishing (TASK-001 P4)"`

---

### Task 10: Trainer and public branding routes

**Files:**
- Create: `src/api/v1/trainer/branding.py`, `branding_schemas.py`, `tests/e2e/test_branding_routes.py`
- Modify: `src/api/v1/trainer/routes.py` (`router.include_router(branding_router)`, inherits the guards), `src/api/v1/public/routes.py`, `schemas.py`, `src/api/providers.py`, `tests/e2e/test_permission_matrix.py`, `tests/unit/test_route_guards.py`

**Step 1: Failing tests**

```python
    Row(HTTPMethod.GET, "/trainer/branding", _OK, _NO, _NO, _NO, _NO),
    Row(HTTPMethod.PATCH, "/trainer/branding", _OK, _NO, _NO, _NO, _NO, {}),
    Row(HTTPMethod.POST, "/trainer/branding/logo/upload-url", _BAD, _NO, _NO, _NO, _NO, {}),
    Row(HTTPMethod.POST, "/trainer/branding/logo/confirm", _BAD, _NO, _NO, _NO, _NO, {}),
```

Add `"GET /public/trainers/{slug}/branding"` to `_OUTSIDE_MATRIX` and to `_PUBLIC_ROUTES` (`"sign-up page branding (FR-053)"`).

E2E: full upload -> confirm -> public read; `PATCH {"primary_colour": "red"}` -> 422; `{"business_name": null}` -> 422 with `details[0].field == "business_name"`; unknown field -> 422; public response has exactly the four fields and `Cache-Control: public, max-age=300`; two-tenant test: trainer A's confirm with trainer B's object key -> 404 and B unchanged.

**Step 2: Implement.** `branding_schemas.py`:

```python
class LogoContentType(StrEnum):
    PNG = "image/png"
    SVG = "image/svg+xml"
    WEBP = "image/webp"


class BrandingResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    # business_name, slug, logo_url, primary_colour, secondary_colour, address, website, description


class UpdateBranding(StrictRequest):
    business_name: str | None = Field(default=None, min_length=1, max_length=150)
    primary_colour: HexColour | None = None
    secondary_colour: HexColour | None = None
    address: str | None = Field(default=None, max_length=255)
    website: AnyHttpUrl | None = None
    description: str | None = Field(default=None, max_length=2000)

    @field_validator("business_name")
    @classmethod
    def _business_name_not_null(cls, name: str | None) -> str | None:
        if name is None:
            raise ValueError("must not be null")
        return name

    @field_validator("website")
    @classmethod
    def _website_fits_column(cls, url: AnyHttpUrl | None) -> AnyHttpUrl | None:
        if url is not None and len(str(url)) > 255:
            raise ValueError("must be at most 255 characters")
        return url


class LogoUploadRequest(StrictRequest):
    content_type: LogoContentType
    size_bytes: int = Field(gt=0, le=MAX_LOGO_BYTES)
```

`UploadUrlResponse` and `ConfirmUploadRequest`: move both from `me/schemas.py` to `common/schemas.py` and import them in both places.

The PATCH handler passes `body.model_dump(exclude_unset=True, mode="json")` (turns `AnyHttpUrl` into `str`). Every handler takes `Depends(require_tenant_scope)` for `trainer_id` and passes `principal.act` as `act_user_id`; errors: `UNAUTHENTICATED, FORBIDDEN, NOT_FOUND, VALIDATION_ERROR, UPLOAD_REJECTED, INVALID_STATE_TRANSITION, NOT_AVAILABLE` as applicable.

Public route:

```python
@router.get(
    "/trainers/{slug}/branding",
    response_model=PublicBranding,
    summary="Branding of a trainer",
    operation_id="public_trainer_branding",
    responses=error_responses(ErrorCode.NOT_FOUND, ErrorCode.RATE_LIMITED),
)
async def public_branding(
    slug: Annotated[str, Path(max_length=60, pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$")],
    response: Response,
    service: Annotated[BrandingService, Depends(get_branding_service)],
) -> PublicBranding:
    view = await service.public_branding(slug)
    response.headers["Cache-Control"] = "public, max-age=300"
    return PublicBranding.model_validate(view)
```

**Step 3:** `uv run pytest -q` -> PASS. **Step 4:** `git commit -m "feat(api): add trainer and public branding routes (TASK-001 P4)"`

---

# Phase D: Camp conversion and documentation

### Task 11: `CampSubmissionReader` seam

**Files:**
- Modify: `src/core/ports.py`, `src/integrations/stub_gateways.py`, `src/services/registration.py`, `src/services/factory.py`, `src/api/state.py`, `src/api/lifespan.py`, `src/api/v1/auth/routes.py`, both test conftests, `tests/integration/test_auth_service_sessions.py`
- Test: `tests/integration/test_registration_service.py`; `tests/e2e/test_register.py` stays unchanged and must pass

**Step 1: Failing test**

```python
async def test__register_from_camp__asks_the_reader_and_stays_unavailable(
    builder: ServiceBuilder, camp_reader: FakeCampSubmissionReader
) -> None:
    submission_id = uuid7()

    with raises(DomainError) as refused:
        await builder.registration().register_from_camp(submission_id)

    assert refused.value.code is ErrorCode.NOT_AVAILABLE
    assert camp_reader.calls == [submission_id]
```

**Step 2: Implement**

```python
class CampSubmissionReader(Protocol):
    """Epic-08 boundary (G-06). The payload is undefined, so nothing is read from it yet."""

    async def ensure_readable(self, submission_id: UUID) -> None:
        """Raises `DomainError(NOT_AVAILABLE)` while Epic-08 is absent."""
        ...
```

`UnavailableCampSubmissionReader.ensure_readable` raises `NOT_AVAILABLE` ("Camp registration is not available yet."). `RegistrationService.register_from_camp(submission_id)` awaits it, then raises the same error, with return type `NoReturn`. The route replaces its inline `raise` with `await service.register_from_camp(camp_submission_id)`; wire it like `purchases` in Task 3.

**Step 3:** PASS. **Step 4:** `git commit -m "feat(registration): put camp conversion behind the Epic-08 port (TASK-001 P4)"`

**Before the conversion can be built, Epic-08 and the product owner must answer:**

1. Payload: which fields, one player or several, how it names the trainer.
2. **Proof of ownership (security blocker).** `?camp_submission_id=<uuid>` on a public route is a bearer credential with no expiry or single use. Anyone holding the URL could register with the submitter's data and read personal data (GDPR, includes minors). Requirement: a single-use, expiring token, mailed to the submitter's address.
3. Acceptance criteria: what "pre-fill" means (a read endpoint, or server-side account creation), and behaviour for an existing account.
4. Consent and retention of submission data.

---

### Task 12: Specs, README and final verification

**Files:**
- Modify: `specs/architect-architecture.md`, `specs/api-designer-spec.md`, `specs/MANIFEST.md`, `README.md`

**Step 1:** Append `### [TASK-001] P4 ...` sections (reference P4-D ids, do not copy the table):

- Architecture: the two new tables, the lock order for approvals (parent user -> idempotency key -> approval -> trainer), the `PurchaseGateway` / `CampSubmissionReader` / `ObjectStorage.read|write` adapter rules (`uploads/` never public; serve SVG with `Content-Security-Policy: default-src 'none'`), and the branding cache.
- API spec: `403 CHILD_FORBIDDEN` on approvals; `409 INVALID_STATE_TRANSITION` on approve; keys stored for successful responses only; endpoint index rows marked delivered; camp still `502`.
- MANIFEST: "Last Updated" dates and one Key Decisions bullet for P4.
- README: new worker jobs and crons.

**Step 2:** Run `/verify` (Full tier, `.claude/DOD.md`): tests, `ruff check`, `ruff format --check`, `mypy`, `pip-audit`, coverage >= 85 % on `src/services/` and `src/api/`.

**Step 3:** `git commit -m "docs(specs): record P4 approvals, child restrictions and branding (TASK-001)"`

---

## Delivery order and risks

Four independently mergeable PRs: **A** (Tasks 1-6), **B** (Task 7, needs A for `child_profile`, `_active_email`, `_send_notice`), **C** (Tasks 8-10, needs Task 1), **D** (Tasks 11-12).

| Risk | Effect | Handling |
|:---|:---|:---|
| No real `PurchaseGateway` | Every approve returns 502 in production; deny works | Expected until Epic-02/05 |
| No object store adapter | Logo upload returns 502; `logo_url` is `null` | Expected (P2-D5) |
| Gateway succeeds, commit fails | Row stays `pending`, purchase done | Adapter idempotency by `approval_id`; a later deny or expiry would still be wrong. Epic-05 needs reconciliation |
| Parent row locked during the gateway call | That parent's login and profile writes wait up to 5 s | Accepted for MVP |
| Orphaned logo objects (failed delete, unconfirmed upload) | Storage growth, retention gap | Extends OI-03.1: purge `uploads/` by lifecycle rule and `logos/{trainer_id}/` on erasure |
| Sweeper and `request` race on the same expired row | One waits or skips | Row lock and `SKIP LOCKED` |

## Open questions

1. P4-D3, D4, D6: confirm.
2. P4-D9: confirm that camp conversion ships as a seam only.
3. Should `Idempotency-Key` on `POST /me/players` (P2-D4) be added to P4? It is about one extra task.
4. A child login with a real email can use password reset on its own mailbox. Email change is already refused for children (P2-D21). Should reset be refused or routed to the parent?
