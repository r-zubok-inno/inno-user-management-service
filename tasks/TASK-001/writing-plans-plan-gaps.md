# Epic-01 Audit Gaps Implementation Plan

**Task:** TASK-001

> **Partly superseded.** G-1..G-6 in `specs/architect-architecture.md` win over this plan. Replaced here: the 7-day sweep
> window and the one-off sweep (G-1), and the verification exemption for unconfirmed charges (G-4). The text below is kept
> as written.

> **For Claude:** Use `git-worktrees` to create isolated workspace, then implement with `coder` skill.

**Goal:** Close the Epic-01 audit gaps: erased-object deletion, `IMPERSONATION_EXPIRED`, approve notice, token purge,
trainer provisioning fields, verification gate, child profile limits, story gaps, permission matrix and load tests.

**Architecture:** No new layers. Changes follow routes -> services -> repositories; two new ARQ jobs for object
deletion, one new cron for token purge, one index-only migration, k6 scripts under `tests/load/`.

**Tech Stack:** Python 3.14, FastAPI, SQLAlchemy 2.x async, Alembic, ARQ, pytest + testcontainers, k6.

**Sources:** epic spec `/home/r_zubok/work/courses/python-accelerator/Task/Epics/Epic-01_User_Management_Authentication_SPEC.md`,
`specs/api-designer-spec.md`, `specs/architect-architecture.md`, `tasks/TASK-001/writing-plans-plan-p4.md`.

---

## Decisions taken in this plan (confirm before or during review)

| ID | Decision | Reason | Confirm with |
|---|---|---|---|
| GAP-D1 | Erasure deletes objects by prefix: a job right after commit, plus a nightly re-sweep of the last 7 days | A failed enqueue is only logged, and a presigned URL can upload after erasure | - |
| GAP-D2 | A child may `PATCH /me` only `school` and `timezone`; other fields give `403 CHILD_FORBIDDEN`. Avatar stays allowed | Spec says "limited fields" without a list; contact and identity data belong to the parent | Product / DPO |
| GAP-D3 | Verification gate: parent must be verified to approve, and for a child purchase that needs no approval. Deny and creating a request stay open | BR-012 gates purchases; no money moves in the open cases | Product |
| GAP-D4 | Approve now notifies the child (replaces P4-D4) | Requested in this task; spec section 11 flow | - |
| GAP-D5 | `ACTIVE_COMMITMENTS.details` = count only | TASK-002 OI-02.1 is newer than the epic text ("rsvp ids") | - |
| GAP-D6 | A dependent link is `share_link` when the parent's own link came from a ShareLink, else `parent` (not `admin`) | Keeps the DB CHECK unchanged | - |
| GAP-D7 | Provisioning `timezone` defaults to `UTC`; `phone`, `address`, `website`, `description` are optional | The spec's example request has `phone` and no `timezone`, and fails with 422 today | - |

**Not changed, recorded deviations:** super_admin does matrix "allowed" actions through impersonation (TASK-002 R-01);
a signed-in trainer or super_admin redeeming a ShareLink gets `409 WRONG_LINK_KIND`, not `403`; a trainer has no
route to read a single player record (Epic-03 CRM, D-08). **Not in scope:** OpenTelemetry, `pip-audit` in CI,
argon2 benchmark, OpenAPI examples.

## Rules for every task

- Work on a new branch from `main`. Run commands from the repository root. Tests need Docker.
- TDD: failing test, minimal code, passing test.
- Before each code commit run `/verify`, or at least:
  `uv run pytest && uv run ruff check . && uv run ruff format --check . && uv run mypy .`
- Tests touch `db_session` only inside `async with db_session.begin()` or through `tests.helpers.read()`.

---

### Task 1: Delete stored objects on erasure

**Files:**
- Create: `src/core/object_keys.py`
- Modify: `src/core/ports.py`, `src/integrations/stub_gateways.py`, `tests/fakes/storage.py`
- Modify: `src/services/erasure.py`, `src/services/factory.py` (`_erasure`), `src/repositories/erasure.py`
- Modify: `src/jobs/identity_jobs.py`, `src/jobs/worker.py`, `src/services/avatars.py`, `src/services/branding.py`
- Test: `tests/e2e/test_admin_erasure.py`, `tests/integration/test_identity_jobs.py`

**Step 1: Write the failing tests**

```python
# tests/integration/test_identity_jobs.py
async def test__purge_erased_objects__deletes_only_that_users_prefixes(
    object_storage: InMemoryObjectStorage,
) -> None:
    user_id, other_id = uuid7(), uuid7()
    for key in (f"avatars/{user_id}/a.png", f"logos/{user_id}/b.svg", f"uploads/logos/{user_id}/c.png"):
        object_storage.put(key, b"x")
    object_storage.put(f"avatars/{other_id}/d.png", b"x")

    await purge_erased_objects({"object_storage": object_storage}, user_id=str(user_id))

    assert list(object_storage.objects) == [f"avatars/{other_id}/d.png"]


async def test__sweep_erased_objects__covers_only_recent_erasures(
    db_session: AsyncSession,
    session_factory_for_jobs: SessionFactory,
    object_storage: InMemoryObjectStorage,
    clock: FrozenClock,
) -> None:
    recent, old = uuid7(), uuid7()
    async with db_session.begin():
        for user_id, erased_at in ((recent, clock.now()), (old, clock.now() - timedelta(days=8))):
            db_session.add(
                UserErasure(
                    id=uuid7(),
                    original_user_id=user_id,
                    original_email_hash="0" * 64,
                    erased_by=uuid7(),
                    erased_at=erased_at,
                    legal_retention_until=date(2033, 1, 1),
                )
            )
    object_storage.put(f"avatars/{recent}/a.png", b"x")
    object_storage.put(f"avatars/{old}/b.png", b"x")

    await sweep_erased_objects(
        {"object_storage": object_storage, "session_factory": session_factory_for_jobs, "clock": clock}
    )

    assert list(object_storage.objects) == [f"avatars/{old}/b.png"]
```

In `test__erase_parent__...` add the `job_queue: InMemoryJobQueue` fixture and assert after the DELETE:

```python
    purged = {
        item.kwargs["user_id"] for item in job_queue.sent if item.job is JobName.PURGE_ERASED_OBJECTS
    }
    assert purged == {str(parent.id), str(child_login.id)}
```

**Step 2:** `uv run pytest tests/integration/test_identity_jobs.py tests/e2e/test_admin_erasure.py -k "erase"`
Expected: FAIL (ImportError).

**Step 3: Implement**

```python
# src/core/object_keys.py
"""Object store prefixes that hold one user's files."""

from uuid import UUID


def avatar_prefix(user_id: UUID) -> str:
    return f"avatars/{user_id}/"


def logo_prefix(trainer_id: UUID) -> str:
    return f"logos/{trainer_id}/"


def logo_upload_prefix(trainer_id: UUID) -> str:
    return f"uploads/logos/{trainer_id}/"


def user_object_prefixes(user_id: UUID) -> tuple[str, str, str]:
    """Deleting an absent prefix is a no-op, so the role does not matter."""
    return avatar_prefix(user_id), logo_prefix(user_id), logo_upload_prefix(user_id)
```

Use these in `avatars.py` (replaces `_prefix`) and `branding.py` (replaces `_upload_prefix` and the `logos/` literal).

`ObjectStorage` protocol, after `delete`:

```python
    async def delete_prefix(self, prefix: str) -> None:
        """Every object under `prefix`, including all versions if the bucket is versioned."""
        ...
```

`UnconfiguredObjectStorage`: `async def delete_prefix(self, prefix: str) -> None: raise _not_available()`.
Fake:

```python
    async def delete_prefix(self, prefix: str) -> None:
        for key in [key for key in self.objects if key.startswith(prefix)]:
            await self.delete(key)
```

`JobName`: add `PURGE_ERASED_OBJECTS = "purge_erased_objects"`.

`ErasureService.__init__` takes `queue: JobQueue` (factory passes `queue=self._queue`, the same object its
`UnitOfWork` flushes). Inside the transaction, after `self._audit.record(...)`:

```python
            for user_id in user_ids:
                self._queue.enqueue_after_commit(
                    JobName.PURGE_ERASED_OBJECTS,
                    job_id=f"{JobName.PURGE_ERASED_OBJECTS.value}:{user_id}",
                    user_id=str(user_id),
                )
```

Replace the comment on `profile.avatar_key = None` with `# object deleted by purge_erased_objects (D-07)`.

`ErasureRepository`:

```python
    async def erased_user_ids_since(self, cutoff: datetime) -> list[UUID]:
        result = await self._session.execute(
            select(UserErasure.original_user_id).where(UserErasure.erased_at >= cutoff)
        )
        return list(result.scalars())
```

`identity_jobs.py`:

```python
_OBJECT_SWEEP_WINDOW = timedelta(days=7)
_STORAGE_TIMEOUT_SECONDS = 30.0
_STORAGE_ERRORS = (ObjectStorageError, TimeoutError, DomainError)  # DomainError: unconfigured store


async def purge_erased_objects(ctx: Mapping[str, Any], *, user_id: str) -> None:
    storage: ObjectStorage = ctx["object_storage"]
    try:
        await _delete_user_objects(storage, UUID(user_id))
    except _STORAGE_ERRORS as exc:
        _retry_or_give_up(ctx, exc, user_id=user_id)


async def sweep_erased_objects(ctx: Mapping[str, Any]) -> None:
    """Nightly: catches lost jobs and uploads made with a presigned URL after erasure."""
    storage: ObjectStorage = ctx["object_storage"]
    clock: Clock = ctx["clock"]
    session_factory: SessionFactory = ctx["session_factory"]
    async with session_factory() as session, session.begin():
        user_ids = await ErasureRepository(session).erased_user_ids_since(
            clock.now() - _OBJECT_SWEEP_WINDOW
        )
    for user_id in user_ids:
        try:
            await _delete_user_objects(storage, user_id)
        except _STORAGE_ERRORS as exc:  # one user must not stop the sweep
            _logger.error("storage.sweep_failed", user_id=str(user_id), error=type(exc).__name__)


async def _delete_user_objects(storage: ObjectStorage, user_id: UUID) -> None:
    for prefix in user_object_prefixes(user_id):
        async with timeout(_STORAGE_TIMEOUT_SECONDS):
            await storage.delete_prefix(prefix)
```

Change `_retry_or_give_up(ctx, exc: Exception, ...)`. In `worker.py`: add `object_storage=UnconfiguredObjectStorage()`
to `ctx`, register `purge_erased_objects` in `functions`, add `cron(sweep_erased_objects, hour=_NIGHTLY_HOUR, minute=45)`.

**Step 4:** rerun the tests plus `tests/unit/test_worker_settings.py`. Expected: PASS.

**Step 5:** `git commit -m "fix(erasure): delete stored avatars and logos of erased users"`

---

### Task 2: Return `IMPERSONATION_EXPIRED` for an expired impersonation token

**Cause:** the access token expires no later than the session, so `codec.decode` raises `UNAUTHENTICATED`
before the session check ever runs. The middleware also skips the audit row for that request.

**Files:**
- Modify: `src/core/security.py`, `src/api/deps.py` (`get_principal`), `src/api/impersonation.py`
- Test: `tests/e2e/test_impersonation_routes.py`

**Step 1: Failing tests** (import `timedelta` is already there)

```python
@mark.parametrize(
    ("minutes", "code"),
    [(60, ErrorCode.IMPERSONATION_EXPIRED), (15, ErrorCode.UNAUTHENTICATED)],
)
async def test__impersonate__expired_access_token_reports_the_session_state(
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    clock: FrozenClock,
    minutes: int,
    code: ErrorCode,
) -> None:
    await create_admin(db_session, hasher)
    target = await create_user(db_session, hasher, email="player@example.com")
    started = await client.post(
        _IMPERSONATE.format(user_id=target.id), json=_REASON, headers=await _admin_headers(client)
    )

    clock.advance(timedelta(minutes=minutes))
    response = await client.get("/api/v1/me", headers=bearer(started.json()["access_token"]))

    assert (response.status_code, response.json()["error_code"]) == (HTTPStatus.UNAUTHORIZED, code)
    assert response.headers["X-Impersonated-By"]  # audited by the middleware
```

At 15 minutes the session is still open, so the client must refresh, not leave impersonation.

**Step 2:** `uv run pytest tests/e2e/test_impersonation_routes.py -k expired_access_token` -> FAIL.

**Step 3: Implement**

```python
# src/core/security.py
class ExpiredTokenError(DomainError):
    """Correctly signed but past `exp`. Carries the claims so callers can tell why."""

    def __init__(self, claims: AccessClaims) -> None:
        super().__init__(ErrorCode.UNAUTHENTICATED, "Authentication required.")
        self.claims = claims

# end of AccessTokenCodec.decode
        if claims.expires_at <= self._clock.now():
            raise ExpiredTokenError(claims)
```

Keep the message identical to `_unauthenticated()`.

```python
# src/api/deps.py, replaces `claims = state.codec.decode(...)`
    try:
        claims = state.codec.decode(credentials.credentials)
    except ExpiredTokenError as expired:
        if expired.claims.act is not None:
            # Raises IMPERSONATION_EXPIRED unless the session is still open.
            await _require_open_impersonation(state, session, expired.claims, expired.claims.act)
        raise
```

```python
# src/api/impersonation.py, _impersonation_claims
    try:
        claims = state.codec.decode(token)
    except ExpiredTokenError as expired:
        claims = expired.claims  # still an act-bearing request: it must be audited (NFR-007)
    except DomainError:
        return None
```

**Step 4:** `uv run pytest tests/e2e/test_impersonation_routes.py tests/e2e/test_impersonation_audit.py tests/e2e/test_principal_deps.py tests/unit/test_access_token_codec.py` -> PASS.

**Step 5:** `git commit -m "fix(impersonation): report IMPERSONATION_EXPIRED for expired tokens"`

---

### Task 3: Notify the child on approve

**Files:** Modify `src/services/approvals.py`; Test `tests/integration/test_approval_service.py`

**Step 1: Failing test**

```python
async def test__approve__mails_child(
    builder: ServiceBuilder, family: Family, pending: ApprovalView, job_queue: InMemoryJobQueue
) -> None:
    await builder.approvals().approve(family.parent.id, pending.id, idempotency_key="k1")

    decisions = [item for item in job_queue.sent if item.job is JobName.NOTIFY_CHILD_DECISION]
    assert [item.job_id for item in decisions] == [f"notify_child_decision:{pending.id}:approved"]
```

In `test__deny__after_a_charge_records_the_row_as_approved` also assert
`job_queue.sent[-1].job is JobName.NOTIFY_CHILD_DECISION` (add the `job_queue` fixture).

**Step 2:** `uv run pytest tests/integration/test_approval_service.py -k "mails_child or after_a_charge"` -> FAIL.

**Step 3: Implement.** Add the method:

```python
    def _notify_child(self, approval: PurchaseApproval) -> None:
        job = JobName.NOTIFY_CHILD_DECISION
        self._queue.enqueue_after_commit(
            job,
            job_id=f"{job.value}:{approval.id}:{approval.status.value}",
            approval_id=str(approval.id),
        )
```

In `_apply`:
- delete the `enqueue_after_commit` block inside `if decision is ApprovalStatus.DENIED` (keep `parent_note`);
- call `self._notify_child(approval)` right after `self._close(approval, decision, now)`;
- in the `charge is ChargeState.CHARGED` branch call it after `self._close(approval, ApprovalStatus.APPROVED, now)`.
  That branch returns the error instead of raising, so the transaction commits and the job is flushed.

A replayed `Idempotency-Key` returns before these lines, so there is one notice per decision.

**Step 4:** `uv run pytest tests/integration/test_approval_service.py tests/integration/test_approval_races.py tests/e2e/test_approval_routes.py` -> PASS (update any job-count assertion).

**Step 5:** `git commit -m "fix(approvals): notify the child when a purchase is approved"`

---

### Task 4: `purge_expired_tokens` nightly job

**Files:**
- Create: `src/db/migrations/versions/0007_token_purge_indexes.py`
- Modify: `src/models/identity.py`, `src/repositories/refresh_tokens.py`, `src/repositories/one_time_tokens.py`,
  `src/jobs/identity_jobs.py`, `src/jobs/worker.py`
- Test: `tests/integration/test_identity_jobs.py`, `tests/integration/test_migrations.py`

**Why the index and the NULL update:** `successor_id` is a self-FK with `ON DELETE RESTRICT`. PostgreSQL checks
`RESTRICT` per row, even inside one statement, and without an index each check scans the table.

**Step 1: Failing test**

```python
async def test__purge_expired_tokens__drops_rows_past_retention_and_stale_grace(
    db_session: AsyncSession,
    hasher: PasswordHasher,
    session_factory_for_jobs: SessionFactory,
    clock: FrozenClock,
    settings: Settings,
) -> None:
    user = await create_user(db_session, hasher)
    now = clock.now()
    successor = _refresh_row(user.id, "new", expires_at=now - timedelta(days=8))
    old = _refresh_row(user.id, "old", expires_at=now - timedelta(days=9))
    kept = _refresh_row(user.id, "kept", expires_at=now + timedelta(days=1))
    kept.consumed_at = now - timedelta(minutes=1)
    kept.grace_ciphertext = b"blob"
    async with db_session.begin():
        db_session.add_all([successor, kept])
        await db_session.flush()
        old.successor_id = successor.id
        db_session.add(old)
        for name, expires_at in (("gone", now - timedelta(days=8)), ("open", now - timedelta(days=6))):
            db_session.add(
                OneTimeToken(
                    id=uuid7(),
                    user_id=user.id,
                    purpose=OneTimeTokenPurpose.EMAIL_VERIFY,
                    token_hash=hash_token(name),
                    expires_at=expires_at,
                )
            )

    await purge_expired_tokens(
        {"session_factory": session_factory_for_jobs, "clock": clock, "settings": settings}
    )

    refresh = await read(
        db_session,
        lambda s: s.execute(select(RefreshToken.token_hash, RefreshToken.grace_ciphertext)),
    )
    one_time = await read(db_session, lambda s: s.execute(select(OneTimeToken.token_hash)))
    assert refresh.all() == [(hash_token("kept"), None)]
    assert one_time.scalars().all() == [hash_token("open")]


def _refresh_row(user_id: UUID, name: str, *, expires_at: datetime) -> RefreshToken:
    return RefreshToken(
        id=uuid7(), user_id=user_id, family_id=uuid4(), token_hash=hash_token(name), expires_at=expires_at
    )
```

**Step 2:** run with `-k purge_expired_tokens` -> FAIL (ImportError).

**Step 3: Implement**

```python
"""indexes used by the expired token purge

Revision ID: 0007
Revises: 0006
"""

from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index("ix_refresh_tokens_successor_id", "refresh_tokens", ["successor_id"])
    op.create_index("ix_refresh_tokens_expires_at", "refresh_tokens", ["expires_at"])


def downgrade() -> None:
    op.drop_index("ix_refresh_tokens_expires_at", table_name="refresh_tokens")
    op.drop_index("ix_refresh_tokens_successor_id", table_name="refresh_tokens")
```

Declare both in `RefreshToken.__table_args__` with `Index(...)` so models match the schema. A plain
`CREATE INDEX` locks writes; on a populated production table use `postgresql_concurrently=True` inside
`op.get_context().autocommit_block()`.

```python
# RefreshTokenRepository
    async def purge_expired(self, cutoff: datetime, limit: int) -> int:
        due = await self._session.execute(
            select(RefreshToken.id).where(RefreshToken.expires_at < cutoff).limit(limit)
        )
        ids = list(due.scalars())
        if not ids:
            return 0
        await self._session.execute(
            update(RefreshToken)
            .where(RefreshToken.successor_id.in_(ids))
            .values(successor_id=None)
            .execution_options(synchronize_session=False)
        )
        await self._session.execute(
            delete(RefreshToken)
            .where(RefreshToken.id.in_(ids))
            .execution_options(synchronize_session=False)
        )
        return len(ids)

    async def clear_stale_grace(self, consumed_before: datetime) -> None:
        """Defence in depth: the decrypt-time check is the real limit."""
        await self._session.execute(
            update(RefreshToken)
            .where(
                RefreshToken.consumed_at < consumed_before,
                RefreshToken.grace_ciphertext.is_not(None),
            )
            .values(grace_ciphertext=None)
            .execution_options(synchronize_session=False)
        )

# OneTimeTokenRepository
    async def delete_expired(self, cutoff: datetime, limit: int) -> int:
        due = select(OneTimeToken.id).where(OneTimeToken.expires_at < cutoff).limit(limit)
        result = await self._session.execute(
            delete(OneTimeToken)
            .where(OneTimeToken.id.in_(due))
            .execution_options(synchronize_session=False)
        )
        return cast("CursorResult[Any]", result).rowcount

# identity_jobs.py
_TOKEN_RETENTION = timedelta(days=7)  # architect section 2


async def purge_expired_tokens(ctx: Mapping[str, Any]) -> None:
    """Nightly cron. Token rows are not audit records; audit_log holds those."""
    clock: Clock = ctx["clock"]
    settings: Settings = ctx["settings"]
    session_factory: SessionFactory = ctx["session_factory"]
    grace = timedelta(seconds=settings.refresh_grace_seconds)
    async with session_factory() as session, session.begin():
        await RefreshTokenRepository(session).clear_stale_grace(clock.now() - grace)
    while True:
        async with session_factory() as session, session.begin():
            cutoff = clock.now() - _TOKEN_RETENTION
            refresh = await RefreshTokenRepository(session).purge_expired(cutoff, _PURGE_BATCH)
            one_time = await OneTimeTokenRepository(session).delete_expired(cutoff, _PURGE_BATCH)
        if refresh < _PURGE_BATCH and one_time < _PURGE_BATCH:
            return
```

Worker: `cron(purge_expired_tokens, hour=_NIGHTLY_HOUR, minute=15)`.

**Step 4:** `uv run pytest tests/integration/test_identity_jobs.py tests/integration/test_migrations.py` -> PASS.

**Step 5:** `git commit -m "feat(jobs): purge expired tokens nightly"`

---

### Task 5: Trainer provisioning fields

**Files:** Modify `src/api/v1/admin/schemas.py`, `src/api/v1/admin/routes.py` (provision handler),
`src/services/admin.py`; Test `tests/e2e/test_admin_provisioning.py`

**Step 1: Failing test** (the epic's example request; reuse the file's admin login helper)

```python
async def test__provision_trainer__accepts_the_spec_request_and_optional_business_fields(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    await create_admin(db_session, hasher)
    headers = bearer((await login(client, "admin@example.com"))["access_token"])
    body = {
        "email": "bob@hoops.io", "first_name": "Bob", "last_name": "Ray", "phone": "+15551234567",
        "business_name": "Hoops Academy", "slug": "hoops-academy", "address": "1 Court St",
        "website": "https://hoops.io", "description": "Basketball school",
    }

    created = await client.post("/api/v1/admin/users/trainers", json=body, headers=headers)
    detail = await client.get(f"/api/v1/admin/users/{created.json()['id']}", headers=headers)

    assert created.status_code == HTTPStatus.CREATED, created.text
    assert (detail.json()["phone"], detail.json()["timezone"]) == ("+15551234567", "UTC")
    assert detail.json()["trainer_profile"] == {
        "business_name": "Hoops Academy", "slug": "hoops-academy", "address": "1 Court St",
        "website": "https://hoops.io/", "description": "Basketball school",
    }
```

**Step 2:** run -> FAIL (422, extra fields).

**Step 3: Implement**

```python
class ProvisionTrainer(StrictRequest):
    # existing fields unchanged, plus:
    phone: str | None = Field(default=None, max_length=32)
    address: str | None = Field(default=None, max_length=255)
    website: HttpUrl | None = None  # HttpUrl rejects javascript: and other schemes
    description: str | None = Field(default=None, max_length=2000)
    timezone: Timezone = "UTC"

    @field_validator("website")
    @classmethod
    def _website_fits_column(cls, url: HttpUrl | None) -> HttpUrl | None:
        if url is not None and len(str(url)) > 255:
            raise ValueError("website is longer than 255 characters")
        return url


class TrainerProfileBrief(BaseModel):
    business_name: str
    slug: str
    address: str | None
    website: str | None
    description: str | None
```

`NewTrainer` gains `phone`, `address`, `website`, `description` (`str | None = None`, after the required fields).
The route passes `website=str(body.website) if body.website else None`. `provision_trainer` sets
`TrainerProfile(..., address=, website=, description=)` and `Profile(..., phone=data.phone)`; `to_detail` fills the
new brief fields. Erasure already nulls them.

**Step 4:** `uv run pytest tests/e2e/test_admin_provisioning.py tests/e2e/test_admin_routes.py tests/integration` -> PASS.

**Step 5:** `git commit -m "feat(admin): accept phone and business details when provisioning a trainer"`

---

### Task 6: Email verification gate on purchases

**Files:** Modify `src/services/approvals.py`, `src/api/v1/me/approvals.py` (add `EMAIL_NOT_VERIFIED` to the
approve `responses=`); Test `tests/integration/test_approval_service.py`

**Step 1: Failing tests**

```python
async def test__approve__unverified_parent_is_refused_but_may_deny(
    builder: ServiceBuilder,
    db_session: AsyncSession,
    family: Family,
    pending: ApprovalView,
    purchases: FakePurchaseGateway,
) -> None:
    await _unverify(db_session, family.parent.id)

    with raises(DomainError) as error:
        await builder.approvals().approve(family.parent.id, pending.id, idempotency_key="k1")
    denied = await builder.approvals().deny(
        family.parent.id, pending.id, parent_note=None, idempotency_key="k2"
    )

    assert (error.value.code, purchases.calls) == (ErrorCode.EMAIL_NOT_VERIFIED, [])
    assert denied.status is ApprovalStatus.DENIED


async def test__request__direct_charge_needs_a_verified_parent(
    builder: ServiceBuilder, db_session: AsyncSession, family: Family
) -> None:
    await _unverify(db_session, family.parent.id)
    async with db_session.begin():
        profile = await db_session.get_one(PlayerProfile, family.profile.id)
        profile.token_spend_requires_approval = False

    with raises(DomainError) as error:
        await builder.approvals().request(family.child.id, _purchase(family, token_amount=5))

    assert error.value.code is ErrorCode.EMAIL_NOT_VERIFIED


async def _unverify(session: AsyncSession, user_id: UUID) -> None:
    async with session.begin():
        (await session.get_one(User, user_id)).is_email_verified = False
```

**Step 2:** run `-k "unverified or verified_parent"` -> FAIL.

**Step 3: Implement.** `_lock_active_parent` returns the locked `User`. In `request`:

```python
            parent = await self._lock_active_parent(found.owner_user_id)
            ...
            if purchase.amount_cents is None and not profile.token_spend_requires_approval:
                _require_verified(parent)
                return None
```

In `_apply`, keep `parent = await self._lock_active_parent(parent_id)` and, after the
`effective_status(...) is not PENDING` block:

```python
        # A marked row only settles an earlier charge, so it is not gated.
        if decision is ApprovalStatus.APPROVED and approval.charge_unconfirmed_at is None:
            _require_verified(parent)  # raising also rolls back the key reservation
```

At the bottom of the module:

```python
def _require_verified(parent: User) -> None:
    if not parent.is_email_verified:
        raise DomainError(ErrorCode.EMAIL_NOT_VERIFIED, "Verify your email first.")
```

**Step 4:** run the three approval test files and `tests/e2e/test_permission_matrix.py`. Parents that approve in
`test_approval_routes.py` / `test_approval_races.py` need `email_verified=True` in their `create_user` call.

**Step 5:** `git commit -m "fix(approvals): require a verified email before a child purchase is charged"`

---

### Task 7: Child profile limits (GAP-D2)

**Files:** Modify `src/services/profile.py`, `src/services/factory.py` (`profile`), `src/api/v1/me/routes.py`
(`CHILD_FORBIDDEN` in PATCH `responses=`); Test `tests/e2e/test_me_routes.py`

**Step 1: Failing test**

```python
@mark.parametrize(
    ("body", "status"),
    [
        ({"school": "Hill High", "timezone": "Europe/Warsaw"}, HTTPStatus.OK),
        ({"phone": "+15550000000"}, HTTPStatus.FORBIDDEN),
        ({"first_name": "New", "school": "Hill High"}, HTTPStatus.FORBIDDEN),
    ],
)
async def test__update_me__child_may_edit_limited_fields_only(
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    body: dict[str, str],
    status: HTTPStatus,
) -> None:
    parent = await create_user(db_session, hasher, email="parent@example.com")
    child = await create_user(db_session, hasher, email="child@example.com")
    await create_player_profile(db_session, parent, is_dependent=True, login_user=child)
    headers = bearer((await login(client, "child@example.com"))["access_token"])

    response = await client.patch("/api/v1/me", json=body, headers=headers)

    assert response.status_code == status, response.text
```

**Step 2:** run -> FAIL for the two 403 cases.

**Step 3: Implement**

```python
_CHILD_EDITABLE = frozenset({"school", "timezone"})

# ProfileService.__init__ takes players: PlayerRepository (factory passes PlayerRepository(self._session))
# update_me, after the row lock and before any write:
            refused = sorted(set(changes) - _CHILD_EDITABLE)
            if refused and await self._players.is_child_login(user_id):
                raise DomainError(
                    ErrorCode.CHILD_FORBIDDEN,
                    "Ask your parent to change these fields.",
                    details={"fields": ",".join(refused)},
                )
```

**Step 4:** `uv run pytest tests/e2e/test_me_routes.py` -> PASS.

**Step 5:** `git commit -m "fix(profile): limit the fields a child can edit"`

---

### Task 8a: Link `source` (US-01.03, US-01.04)

**Files:** Modify `src/repositories/players.py`, `src/services/players.py`, `src/api/v1/me/player_schemas.py`;
Test `tests/e2e/test_me_players.py`

**Step 1: Failing test**

```python
@mark.parametrize("source", [LinkSource.SHARE_LINK, LinkSource.PARENT])
async def test__create_dependent__link_source_follows_the_parents_own_link(
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    clock: FrozenClock,
    source: LinkSource,
) -> None:
    trainer = await create_trainer(db_session, hasher)
    parent = await create_user(db_session, hasher, email="parent@example.com")
    own = await create_player_profile(db_session, parent)
    link = await link_player(db_session, trainer, own, linked_at=clock.now())
    if source is LinkSource.SHARE_LINK:
        share_link = await create_share_link(db_session, trainer)
        async with db_session.begin():
            link.source, link.share_link_id = source, share_link.id
    headers = bearer((await login(client, "parent@example.com"))["access_token"])
    body = {"display_name": "Sam", "birth_date": "2018-05-01", "gender": "female",
            "trainer_ids": [str(trainer.id)]}

    response = await client.post("/api/v1/me/players", json=body, headers=headers)

    assert [item["source"] for item in response.json()["links"]] == [source.value]
```

**Step 2:** run -> FAIL (`KeyError: 'source'`).

**Step 3: Implement**
- `LinkRow` and `TrainerLinkOut` gain `source: LinkSource`; fill it in `links_for` and `to_link_out`.
- Repository:

```python
    async def own_share_link_id(self, owner_id: UUID, trainer_id: UUID) -> UUID | None:
        """The ShareLink behind the adult's own active link with this trainer, if any."""
        result = await self._session.execute(
            select(TrainerPlayerLink.share_link_id)
            .join(PlayerProfile, PlayerProfile.id == TrainerPlayerLink.player_profile_id)
            .where(
                own_profile_clause(owner_id),
                TrainerPlayerLink.trainer_id == trainer_id,
                TrainerPlayerLink.status == LinkStatus.ACTIVE,
                TrainerPlayerLink.source == LinkSource.SHARE_LINK,
            )
            .limit(1)
        )
        return result.scalar_one_or_none()
```

- `_new_link(..., share_link_id: UUID | None)` sets `share_link_id` and
  `source=LinkSource.SHARE_LINK if share_link_id else LinkSource.PARENT`.
- `create` and `add_trainer` look it up per trainer and pass it; the reactivation branch in `add_trainer` sets
  `source` and `share_link_id` the same way.

**Step 4:** `uv run pytest tests/e2e/test_me_players.py tests/integration/test_player_service.py` -> PASS
(update expected link dicts).

**Step 5:** `git commit -m "feat(players): expose and inherit the trainer link source"`

---

### Task 8b: `COACH_ALREADY_ASSIGNED` names the current trainer (US-01.08)

**Files:** Modify `src/repositories/coaches.py`, `src/services/registration.py` (`_join_as_coach` only);
Test `tests/integration/test_registration_service.py` or `tests/e2e/test_coaches.py`

**Step 1:** in the existing "coach already active elsewhere" redemption test assert
`error.value.details == {"trainer_id": str(first.id), "trainer_business_name": "Acme Tennis"}` -> FAIL.

**Step 3:**

```python
    async def business_name_of(self, trainer_id: UUID) -> str | None:
        result = await self._session.execute(
            select(TrainerProfile.business_name).where(TrainerProfile.user_id == trainer_id)
        )
        return result.scalar_one_or_none()

# _join_as_coach
            name = await self._coaches.business_name_of(current.trainer_id)
            raise DomainError(
                ErrorCode.COACH_ALREADY_ASSIGNED,
                "Coach is already active under a trainer.",
                details={"trainer_id": str(current.trainer_id), "trainer_business_name": name or ""},
            )
```

Do **not** add details in `ShareLinkService.create`: there the caller is another trainer, and it would leak the tenant.

**Step 5:** `git commit -m "feat(coaches): name the current trainer in COACH_ALREADY_ASSIGNED"`

---

### Task 8c: `ACTIVE_COMMITMENTS` reports a count (GAP-D5)

**Files:** Modify `src/core/ports.py`, `src/services/commitments.py`, `src/integrations/stub_gateways.py`,
`tests/fakes/rsvp.py`, `tests/unit/test_stub_gateways.py`, `tests/integration/test_player_service.py`,
`tests/integration/test_trainer_players_service.py`; Test `tests/e2e/test_me_players.py`

**Step 1:** in the existing `ACTIVE_COMMITMENTS` e2e test assert `response.json()["details"] == {"count": "1"}`
(if the error body serialises a mapping differently, match `ErrorResponse`) -> FAIL.

**Step 3:** replace `has_future_paid_commitments(...) -> bool` with

```python
    async def future_paid_commitments(
        self, *, player_profile_id: UUID, trainer_ids: Sequence[UUID]
    ) -> Sequence[UUID]:
        """Ids of the RSVPs that block removal; empty means none."""
        ...
```

Stub returns `()`. Fake returns `[trainer_id for trainer_id in trainer_ids if (player_profile_id, trainer_id) in self.blocked]`
(one stand-in id per blocked pair). Guard:

```python
        if blocking:
            raise DomainError(
                ErrorCode.ACTIVE_COMMITMENTS,
                "A paid booking blocks this change.",
                details={"count": str(len(blocking))},
            )
```

Rename the method in the two integration tests that mock it by name.

**Step 5:** `git commit -m "feat(players): report the number of blocking commitments"`

---

### Task 9: Permission matrix tests (spec section 6)

**Files:** Modify `tests/e2e/test_permission_matrix.py`, `tests/e2e/test_tenant_isolation.py`

These are characterisation tests: they should pass at once. A failure is a real defect; stop and use `/debugger`.

**Step 1:** add admin rows to `_MATRIX` and remove those paths from `_OUTSIDE_MATRIX`
(keep `GET /me`, `PATCH /me`, `POST /me/password` outside: every role is allowed).

```python
_ADMIN = f"/admin/users/{_MISSING}"

    Row(HTTPMethod.GET, "/admin/users", _NO, _NO, _NO, _NO, _OK),
    Row(HTTPMethod.GET, _ADMIN, _NO, _NO, _NO, _NO, _GONE),
    Row(HTTPMethod.PATCH, _ADMIN, _NO, _NO, _NO, _NO, _GONE, {}),
    Row(HTTPMethod.DELETE, _ADMIN, _NO, _NO, _NO, _NO, _GONE, {}),
    Row(HTTPMethod.POST, "/admin/users/trainers", _NO, _NO, _NO, _NO, _BAD, {}),
    Row(HTTPMethod.POST, f"{_ADMIN}/impersonate", _NO, _NO, _NO, _NO, _GONE, {"reason": "ticket 4711"}),
    Row(HTTPMethod.POST, f"{_ADMIN}/resend-invite", _NO, _NO, _NO, _NO, _GONE),
    Row(HTTPMethod.POST, f"{_ADMIN}/deactivate", _NO, _NO, _NO, _NO, _GONE, {}),
    Row(HTTPMethod.POST, f"{_ADMIN}/reactivate", _NO, _NO, _NO, _NO, _GONE, {}),
```

**Step 2:** add the ShareLink consumption cells (they need a real code, so they are not rows):

```python
@mark.parametrize(
    ("caller", "status", "code"),
    [
        (Caller.CHILD, HTTPStatus.FORBIDDEN, ErrorCode.CHILD_CANNOT_REDEEM),
        # Documented deviation from section 6 (api-designer-spec): 409, not 403.
        (Caller.TRAINER, HTTPStatus.CONFLICT, ErrorCode.WRONG_LINK_KIND),
        (Caller.SUPER_ADMIN, HTTPStatus.CONFLICT, ErrorCode.WRONG_LINK_KIND),
    ],
)
async def test__permission_matrix__share_link_consumption(
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    clock: FrozenClock,
    caller: Caller,
    status: HTTPStatus,
    code: ErrorCode,
) -> None:
    headers = await _sign_in(client, db_session, hasher, clock, caller)
    owner = await create_trainer(db_session, hasher, email="other@example.com", slug="other")
    link = await create_share_link(db_session, owner)

    response = await client.post(f"/api/v1/auth/register?share_code={link.code}", headers=headers)

    assert (response.status_code, response.json()["error_code"]) == (status, code)
```

`_sign_in` creates trainers as verified. If `create_admin` or the trainer caller returns `EMAIL_NOT_VERIFIED`,
fix the fixture, not the expectation.

**Step 3:** guard the "own tenant" cells so new routes cannot skip isolation. Move the parametrize list into a
module constant `_FOREIGN_RESOURCE_CASES` and add:

```python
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
```

**Step 4:** `uv run pytest tests/e2e/test_permission_matrix.py tests/e2e/test_tenant_isolation.py` -> PASS.

**Step 5:** `git commit -m "test(rbac): cover admin routes, link consumption and tenant isolation completeness"`

---

### Task 10: Load tests (NFR-001..004, epic section 13)

**Files:** Create `tests/load/{seed.py,common.js,login.js,me.js,admin_users.js,register.js,README.md}`

No new Python dependency; k6 runs as a binary or a pinned `grafana/k6` image. No app change is needed for rate
limits: k6 connects from `127.0.0.1`, which `forwarded_allow_ips` already trusts, so each request sends its own
`X-Forwarded-For`. Run only against a disposable local database.

**Step 1: Seed script**

```python
"""Seeds a disposable database for k6. Run: `uv run python -m tests.load.seed`."""

from asyncio import run
from os import environ
from uuid import UUID, uuid7

from sqlalchemy import insert
from sqlalchemy.engine import make_url

from src.core.config import get_settings
from src.core.security import PasswordHasher
from src.db.session import create_engine
from src.models.enums import Role, ShareLinkKind, UserStatus
from src.models.identity import Profile, User
from src.models.profiles import ShareLink, TrainerProfile

_USERS = 10_000
_SHARE_CODE = "loadteststaticcode0001"


async def seed() -> None:
    settings = get_settings()
    database = make_url(settings.database_url).database or ""
    if not database.endswith("_load"):
        raise SystemExit("Refusing to seed: the database name must end with '_load'.")
    hasher = PasswordHasher(
        time_cost=settings.argon2_time_cost,
        memory_cost_kib=settings.argon2_memory_cost_kib,
        parallelism=settings.argon2_parallelism,
    )
    password_hash = await hasher.hash(environ["LOAD_PASSWORD"])
    accounts: list[tuple[UUID, str, Role]] = [
        (uuid7(), "admin@load.example.com", Role.SUPER_ADMIN),
        (uuid7(), "trainer@load.example.com", Role.TRAINER),
        *((uuid7(), f"user{number}@load.example.com", Role.PLAYER) for number in range(_USERS)),
    ]
    trainer_id = accounts[1][0]
    engine = create_engine(settings.database_url)
    async with engine.begin() as connection:
        await connection.execute(
            insert(User),
            [
                {"id": user_id, "email": email, "password_hash": password_hash, "role": role,
                 "status": UserStatus.ACTIVE, "is_email_verified": True}
                for user_id, email, role in accounts
            ],
        )
        await connection.execute(
            insert(Profile),
            [{"user_id": user_id, "first_name": "Load", "last_name": "User"} for user_id, _, _ in accounts],
        )
        await connection.execute(
            insert(TrainerProfile),
            [{"user_id": trainer_id, "business_name": "Load Academy", "slug": "load-academy"}],
        )
        await connection.execute(
            insert(ShareLink),
            [{"id": uuid7(), "code": _SHARE_CODE, "trainer_id": trainer_id, "created_by": trainer_id,
              "kind": ShareLinkKind.PLAYER_STATIC}],
        )
    await engine.dispose()


if __name__ == "__main__":
    run(seed())
```

**Step 2: k6 scripts**

```javascript
// tests/load/common.js
import http from 'k6/http';
import { check } from 'k6';

export const BASE = `${__ENV.BASE_URL || 'http://127.0.0.1:8000'}/api/v1`;
export const PASSWORD = __ENV.LOAD_PASSWORD;

// A distinct client address per request keeps per-IP limits out of the measurement.
export function headers(index, token) {
  const result = {
    'Content-Type': 'application/json',
    'X-Forwarded-For': `10.${(index >> 16) & 255}.${(index >> 8) & 255}.${index & 255}`,
  };
  if (token) result.Authorization = `Bearer ${token}`;
  return result;
}

export function login(email, index) {
  const response = http.post(
    `${BASE}/auth/login`,
    JSON.stringify({ identifier: email, password: PASSWORD }),
    { headers: headers(index), tags: { name: 'login' } },
  );
  check(response, { 'login 200': (r) => r.status === 200 });
  return response.json('access_token');
}
```

```javascript
// tests/load/login.js  (NFR-001: p95 < 300 ms at 50 RPS)
import { scenario } from 'k6/execution';
import { login } from './common.js';

export const options = {
  scenarios: { login: { executor: 'constant-arrival-rate', rate: 50, timeUnit: '1s', duration: '60s', preAllocatedVUs: 100 } },
  thresholds: { 'http_req_duration{name:login}': ['p(95)<300'], checks: ['rate==1'], dropped_iterations: ['count==0'] },
};

export default function () {
  const n = scenario.iterationInTest % 10000; // each identifier once: limit is 5/min
  login(`user${n}@load.example.com`, n);
}
```

```javascript
// tests/load/me.js  (NFR-002: GET /me p95 < 100 ms, other profile GETs < 200 ms)
import http from 'k6/http';
import { check } from 'k6';
import { scenario } from 'k6/execution';
import { BASE, headers, login } from './common.js';

export const options = {
  setupTimeout: '5m',
  scenarios: { reads: { executor: 'constant-arrival-rate', rate: 50, timeUnit: '1s', duration: '60s', preAllocatedVUs: 50 } },
  thresholds: {
    'http_req_duration{name:me}': ['p(95)<100'],
    'http_req_duration{name:profile}': ['p(95)<200'],
    checks: ['rate==1'],
  },
};

export function setup() {
  // 200 principals keep each one far below 300 requests/min.
  return Array.from({ length: 200 }, (_, n) => login(`user${n}@load.example.com`, n));
}

export default function (tokens) {
  const i = scenario.iterationInTest;
  const params = (name) => ({ headers: headers(i, tokens[i % tokens.length]), tags: { name } });
  check(http.get(`${BASE}/me`, params('me')), { 'me 200': (r) => r.status === 200 });
  check(http.get(`${BASE}/me/players`, params('profile')), { 'players 200': (r) => r.status === 200 });
}
```

```javascript
// tests/load/admin_users.js  (NFR-003: p95 < 500 ms over 10 000 users)
import http from 'k6/http';
import { check } from 'k6';
import { BASE, headers, login } from './common.js';

export const options = {
  scenarios: { directory: { executor: 'constant-arrival-rate', rate: 4, timeUnit: '1s', duration: '60s', preAllocatedVUs: 10 } },
  thresholds: { 'http_req_duration{name:directory}': ['p(95)<500'], checks: ['rate==1'] },
};

export function setup() {
  return login('admin@load.example.com', 1);
}

export default function (token) {
  const response = http.get(`${BASE}/admin/users?limit=50`, { headers: headers(1, token), tags: { name: 'directory' } });
  check(response, { 'directory 200': (r) => r.status === 200 });
}
```

```javascript
// tests/load/register.js  (NFR-004: p95 < 400 ms at 100 concurrent)
import http from 'k6/http';
import { check } from 'k6';
import { scenario } from 'k6/execution';
import { BASE, PASSWORD, headers } from './common.js';

export const options = {
  scenarios: { register: { executor: 'shared-iterations', vus: 100, iterations: 1000 } },
  thresholds: { 'http_req_duration{name:register}': ['p(95)<400'], checks: ['rate==1'] },
};

export default function () {
  const i = scenario.iterationInTest;
  const body = {
    email: `new-${__ENV.RUN_ID}-${i}@load.example.com`,
    password: PASSWORD,
    first_name: 'Load',
    last_name: 'New',
    timezone: 'UTC',
  };
  const response = http.post(`${BASE}/auth/register?share_code=loadteststaticcode0001`, JSON.stringify(body), {
    headers: headers(i), tags: { name: 'register' },
  });
  check(response, { 'register 201': (r) => r.status === 201 });
}
```

The 200-concurrent / 0-lost-writes target is already covered by
`tests/integration/test_registration_races.py`; do not duplicate it.

**Step 3: `tests/load/README.md`** with these steps: create database `identity_load`; export `DATABASE_URL`,
`REDIS_URL`, secrets and `LOAD_PASSWORD` (12+ characters, throwaway) in the shell; `uv run alembic upgrade head`;
`uv run python -m tests.load.seed`; `uv run uvicorn --factory src.main:create_app --workers <cores>`; then
`k6 run -e LOAD_PASSWORD="$LOAD_PASSWORD" -e RUN_ID=$(date +%s) tests/load/<script>.js`. Flush Redis and recreate
the database between runs. Add the index check for NFR-003:
`EXPLAIN ANALYZE SELECT u.id FROM users u JOIN profiles p ON p.user_id = u.id ORDER BY u.created_at, u.id LIMIT 51;`
(match the statement in `AdminRepository.list_users`) and expect an index scan on `ix_users_created_at_id`.

Sizing: one argon2 hash uses 64 MiB and up to 4 threads, so 50 RPS needs about 5 cores and more than one worker
(`hashing_concurrency` defaults to 4 per process).

**Step 4: Run all four** and record p95 values, hardware and worker count in the chat / PR description. A missed
threshold is a finding to report, not a threshold to raise.

**Step 5:** `git commit -m "test(load): add k6 scripts and seed for NFR-001..004"`

---

### Task 11: Specs and final verification

**Files:** Modify `specs/api-designer-spec.md`, `specs/architect-architecture.md`, `specs/MANIFEST.md`, `README.md`

Update, without duplicating this plan:
- `ProvisionTrainer` and `TrainerProfileBrief` fields; `TrainerLinkOut.source`.
- Error catalogue: `EMAIL_NOT_VERIFIED` (purchases), `CHILD_FORBIDDEN` (`PATCH /me` fields),
  `ACTIVE_COMMITMENTS.details.count`, `COACH_ALREADY_ASSIGNED.details`, expired token with an ended session.
- Jobs: `purge_erased_objects`, `sweep_erased_objects`, `purge_expired_tokens`; `ObjectStorage.delete_prefix`;
  approve notifies the child (supersedes P4-D4); migration 0007.

Then run `/verify` (coverage >= 85 % on `src/services` and `src/api`, `uv run alembic downgrade base` covered by
`test_migrations.py`).

`git commit -m "docs: record the Epic-01 gap fixes"`

## Release notes for the reviewer

- A real `ObjectStorage` adapter does not exist yet. Until it does, `purge_erased_objects` dead-letters after
  5 tries and the sweep logs `storage.sweep_failed`. Objects erased more than 7 days before the adapter ships
  need a one-off sweep over `user_erasures`.
- Deploy the worker before or with the API: an old worker does not know `purge_erased_objects`.
- Rollback: all changes are code-only except migration 0007 (indexes), which downgrades cleanly.
