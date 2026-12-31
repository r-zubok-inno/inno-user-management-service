# Architecture

> Living specification. Each task appends a `### [TASK-N]` section. Requirements and the design rationale live in
> `tasks/TASK-N/`. This file records the **architectural decisions** that code must follow, and refers to the task
> documents for everything else.

## System Overview

A FastAPI service that owns identity, authentication, RBAC and trainer tenancy for the platform. Epics 02–08 use
its `deps.py` (`current_principal`, `require_role`, `require_tenant_scope`) and do not compute identity themselves.

| Component | Technology |
|:---|:---|
| HTTP | FastAPI + Uvicorn, Python ≥ 3.14 |
| Persistence | PostgreSQL 16, SQLAlchemy 2.x async (`asyncpg`), Alembic |
| Cache / rate limit / job broker | Redis 7 |
| Background jobs | ARQ behind the `JobQueue` Protocol |
| Security primitives | `argon2-cffi` (Argon2id), PyJWT (pinned algorithm + `kid`), `zxcvbn`, stdlib `hmac`/`secrets` |
| Observability | structlog JSON (PII redaction), OpenTelemetry |

## Layering (all tasks)

```
api/v1/<domain>/routes.py  ->  services/*  ->  repositories/*  ->  models/*
        |                          |
     api/deps.py              core/ports.py (Protocols: Clock, EmailSender, ObjectStorage, JobQueue, gateways)
```

- Layer-first under `src/` (decided in TASK-001 requirements; overrides the skill's feature-first default because
  Conventions §2 is layer-first and Epics 02–08 follow it).
- Routes never touch sessions. Services own `async with session.begin()`. Repositories never commit.
- Tenant-scoped repositories take `trainer_id` as a required positional argument and expose no bare `get(id)`.
- Domain code gets time from `Clock` and never calls `datetime.now()`.

---

### [TASK-001] Epic-01 Identity & Auth: core architecture decisions (2026-12-14)

**Sources:** `tasks/TASK-001/requirements-analyst-requirements.md` (FR/NFR/BR/G ids),
`tasks/TASK-001/brainstorm-design.md` (D-01…D-12, data model deltas, flows). This section does not repeat them.
It fixes the five areas below and changes three brainstorm details (marked **ADR change**).

**Module placement**

| Concern | Location |
|:---|:---|
| Principal, role, tenant, password-change gate | `src/api/deps.py` |
| JWT, refresh primitives, Argon2id, grace-entry crypto | `src/core/security.py` |
| Ports (Protocols) and their adapters | `src/core/ports.py`; adapters in `src/integrations/{arq_queue,smtp_email,s3_storage}.py`; fakes in `tests/fakes/` |
| Unit of work + after-commit hooks | `src/db/session.py` |
| One-time tokens | `src/models/identity.py` (`OneTimeToken`), `src/repositories/one_time_tokens.py`, used by `AuthService`/`ProfileService` |
| Audit | `src/models/audit.py`, `src/repositories/audit.py`, `src/services/audit.py` (`AuditService`) |
| Jobs | `src/jobs/identity_jobs.py` (job functions) and `src/jobs/worker.py` (`WorkerSettings`) |

#### 1. Token-based tenant switching (D-01, G-01)

- **Pattern:** the tenant is a claim, not a header. `trainer_id` lives in the access JWT **and** on the refresh-token
  row (`refresh_tokens.trainer_id UUID NULL`). Without the column a refresh would fall back to a default context and
  undo the switch.
- **ADR change:** `POST /auth/switch-context` returns a **token pair**. It rotates the refresh token inside the same
  family and stores the new `trainer_id`. It does not return only an access token. Reuse detection stays per family.
- **Validation points:**
  1. switch-context: the link must be `active` (player: `trainer_player_links`; coach: `coach_profiles.is_active`;
     child: a link on the child's own profile only) and the trainer user must be `active`. Otherwise `404 CONTEXT_NOT_LINKED`.
  2. Every request: `current_principal` loads user status **and** link validity in one indexed query. The result
     goes into the D-12 Redis cache (30 s) as one Redis hash `principal:{user_id}` with one field per tenant context; `DEL` invalidates every context (same 30 s TTL). Link deactivation, coach
     deactivation and trainer deactivation delete the affected keys after commit. This puts a hard upper bound of 30 s on stale tenant access.
     Checking only at refresh would allow up to 15 min, which NFR-006 does not accept.
- **Default context at login:** the most recently linked active trainer. Trainers: their own id. super_admin: `null` +
  `SuperAdminScope`.
- **Trade-off:** one extra query (or cache hit) per request in exchange for not having to revoke tokens on link changes. Measured against NFR-002.
- **Cache write race:** `invalidate` also bumps `principal_gen:{user_id}`. The reader takes the generation before the DB load and `set` is refused (WATCH on the generation key) if it moved, so a read that raced a committed writer is never written back.
- **Accepted gap (access-token revocation):** access JWTs are stateless and `get_principal` does not check the refresh `family_id`. After logout, password change/reset or reuse detection the already issued access token stays valid until it expires (`access_ttl_seconds`, 15 min). Status changes are read from the database on every request (01.12#1); role and tenant-link changes are re-read with the 30 s cache bound above. If this gap becomes unacceptable, add a Redis "revoked family" set with TTL = access TTL and check it in `get_principal`.
- **Client IP:** the app installs uvicorn `ProxyHeadersMiddleware` with `FORWARDED_ALLOW_IPS` (default `127.0.0.1`), so `request.client` is the real client only when the peer is a trusted proxy. Rate limits and `ip_hash` depend on it; never set `*` in production.

#### 2. One-time tokens table (D-02, G-03, G-07)

- **Schema additions to the brainstorm table:** partial index `ix_ott_user_purpose_open (user_id, purpose) WHERE used_at IS NULL`;
  `created_at`. `token_hash` is SHA-256 of a 256-bit `secrets.token_urlsafe(32)`.
- **Issue:** in the same transaction, mark open tokens of the same `(user_id, purpose)` as used. Only the latest link
  works, which limits the damage from an old email that leaks.
- **Consume:** the atomic conditional `UPDATE … RETURNING` from the brainstorm, in the same transaction as its effect (password
  set, email swap). A rollback leaves the token unused. Wrong, used and expired tokens give the same `TOKEN_INVALID`, so the response does not reveal which case applied.
- **PII:** `payload` holds the new email only for `email_change`. GDPR erasure sets `payload = NULL` on all of the user's rows.
  `purge_expired_tokens` (nightly) deletes rows with `expires_at < now() - 7 d`. They are not audit records; audit_log holds those.
- **Why not Redis:** the table survives restarts, works with transactional consume, and lets you inspect a token. Each issue costs one row.

#### 3. audit_log (D-03, G-17, NFR-007, SEC-06)

- **Ownership:** this epic creates the table and the migration. Epic-07 takes it over later without changing the schema, so the table has
  **no FKs** (rows must outlive and stay independent of identity rows, and Epic-07 may move it).
- **Append-only:** the application DB role gets `INSERT, SELECT` only (granted in the migration). `AuditService` exposes `record(...)`.
  It has no update or delete methods.
- **No PII in `metadata`:** only ids, codes and changed field *names*. The GDPR scan test covers this table.
- **Transaction rules:**
  - State-changing actions: the audit row is written in the **same transaction** as the change, so the two cannot diverge.
  - Impersonation per-request audit: the middleware inserts the row in its own short transaction **before** the
    handler runs (fail-closed). An audit write failure returns `503` and the handler does not run. This is what makes NFR-007's
    100 % achievable for GETs, which have no business transaction.
  - Refresh-reuse detection: write the audit row together with the family revocation.
- **Scalability:** index `(target_type, target_id, occurred_at)` + `(actor_user_id, occurred_at)`. Monthly range
  partitioning can wait until Epic-07. The schema is already compatible with it because `occurred_at` is part of every query path.

#### 4. ARQ behind the `JobQueue` Protocol (D-06, BR-015)

```python
class JobQueue(Protocol):
    def enqueue_after_commit(self, job: JobName, *, job_id: str, **kwargs: str | int) -> None: ...
```

- **Token delivery (decision A2):** `one_time_tokens.delivery_ciphertext` holds the raw token, AES-GCM encrypted (HKDF key from `DELIVERY_ENCRYPTION_KEY`, row id as associated data). Email jobs receive only `ott_id`, load the row, decrypt, send, then null the column. The column is also nulled when the token is consumed or superseded. No secret is placed in Redis; ARQ `keep_result=0`.
- `JobName` is a `StrEnum`. Arguments are ids or scalars only (BR-015), never PII and never ORM objects.
- `job_id` is deterministic (for example `send_verification_email:{ott_id}`). ARQ ignores a duplicate `_job_id` while one with the same id is queued or running,
  and every job also checks an idempotency guard in state (`one_time_tokens.used_at`, `purchase_approvals.status`).
- **After-commit buffer:** the unit of work (`db/session.py`) collects the calls and flushes them in an `after_commit` hook, and discards them on rollback.
  **Known gap:** a crash between commit and flush loses the job. This is accepted for MVP because every affected email can be
  re-triggered by the user (resend verification, reset again) or the admin (re-provision returns `EMAIL_TAKEN` →
  a resend-invite action is needed, raised to `/api-designer`). Upgrade path: a transactional outbox table + relay
  behind the same Protocol, with no service changes.
- **Isolation of ARQ:** only `integrations/arq_queue.py` and `jobs/identity_jobs.py` import `arq`. Retry policy: 5 tries,
  exponential backoff, then a `job.dead_letter` log record. Crons live in `WorkerSettings.cron_jobs`.
- **Deployment:** a separate worker process (`arq src.jobs.worker.WorkerSettings`) using the same image. The worker scales separately from the API.

#### 5. Refresh rotation with grace window (D-09, FR-002, BR-004)

- **ADR change:** the grace entry is stored in **Postgres**, not Redis: `refresh_tokens.grace_ciphertext BYTEA NULL`
  on the consumed row, written in the same transaction that inserts the successor.
  - Reason: with Redis the entry can only be written after commit (writing it before commit could hand out a successor that was rolled back). A
    client retry that arrives between commit and the Redis write sees a consumed token with no grace entry and revokes the
    family. That is a false reuse detection, and it happens under exactly the network conditions the grace window exists for.
  - Encryption stays as in the brainstorm: AES-GCM with a key derived by HKDF-SHA256 from the *presented plaintext* token. The DB stores only
    its hash, so a DB dump cannot decrypt the successor.
- **Flow (single transaction, `SELECT … FOR UPDATE` on the presented hash):**
  1. Not found, expired or revoked → `401`.
  2. Consumed and `now - consumed_at ≤ 5 s` and `grace_ciphertext` decrypts → return that successor pair (new access
     JWT, same successor refresh). Return it only if the successor is itself still unconsumed and unrevoked. Otherwise treat it as reuse.
  3. Consumed otherwise → revoke the family, write audit, `401 REFRESH_REUSE_DETECTED`.
  4. Unused → set `consumed_at`, insert the successor (same `family_id`, same `trainer_id`), set `grace_ciphertext`, commit.
- **Cleanup:** `purge_expired_tokens` nulls `grace_ciphertext` older than 5 s, as defence in depth. The decrypt-time check is the
  primary control.
- **Accepted risk:** an attacker who holds a stolen token and presents it within 5 s of the legitimate rotation gets the same successor
  without triggering reuse detection. The window is short and the token is bound to the same family, so a later reuse still
  revokes everything.
- `refresh_tokens.successor_id` links the consumed row to its successor so the grace path can check the successor is still unconsumed and unrevoked. Access tokens carry the refresh family id as claim `fid`.
- **Indexes:** `token_hash UNIQUE`; `ix_refresh_family_open (family_id) WHERE revoked_at IS NULL`.

**Security checklist**

- [x] AuthN: JWT access (15 min, pinned alg, `kid`) + opaque rotating refresh
- [x] AuthZ: `require_role` + service-level permission matrix + tenant claim checked per request
- [x] Input validation: Pydantic `extra="forbid"` at the boundary, password policy D-05
- [x] Rate limiting: Redis fixed window (FR-007)
- [x] Audit: append-only `audit_log`, same-transaction writes, fail-closed impersonation audit
- [x] Secrets at rest: only hashes for refresh and OTT; grace successor encrypted; IP/UA HMAC

**Scalability checklist**

- [x] Indexes listed above + brainstorm data-model table
- [x] Caching: principal/link cache 30 s with explicit invalidation; public branding 5 min
- [x] Async: ARQ worker, separate deployment
- [x] Horizontal: API is stateless (all state in Postgres/Redis). Argon2 sizing per NFR-005 (about 5 cores at 50 RPS login)

**Open items handed forward**

- ~~Resend-trainer-invite endpoint~~ resolved: `POST /admin/users/{id}/resend-invite` exists in the API spec.
- ~~G-16 cp314 wheel check~~ resolved 2026-12-14 (wheels resolve and install on 3.14).

---

### [TASK-002] Epic-01 P3/P4 residual decisions R-01..R-04 (2026-12-15)

**Sources:** `tasks/TASK-002/brainstorm-design.md` (R-01..R-06), `tasks/TASK-002/requirements-analyst-requirements.md`
(N-06). The TASK-001 section stays valid. This section adds rules on top of it. Error codes and HTTP statuses are in the
catalogue in `specs/api-designer-spec.md` and are not repeated here.

**Module placement**

| Concern | Location |
|:---|:---|
| Trainer-emptiness check for erasure (R-02) | `src/services/admin.py` (`AdminService.erase`); counts in `src/repositories/tenancy.py` (`TenancyRepository.trainer_occupancy`) |
| Approval expiry predicate and lazy flip (R-03) | `src/services/approvals.py` (`_assert_pending_and_not_expired`, module-private); `src/repositories/approvals.py` |
| Approval sweeper (R-03) | `src/jobs/identity_jobs.py` (`expire_purchase_approvals`, cron every 5 min) |
| Trainer ends a player link (OI-02.1) | `src/services/trainer_players.py` (`TrainerPlayersService.end_link`), shares the commitment port with the parent unlink |
| Impersonation target guard (R-04) | `src/services/impersonation.py` (`ImpersonationService.start`) |
| New codes `TENANT_NOT_EMPTY`, `TARGET_NOT_ACTIVE` | `src/core/errors.py` (`ErrorCode` + status map); catalogue row in `specs/api-designer-spec.md` |

#### R-01. super_admin has no direct parent actions (N-06)

- **Rule:** dependent creation (`POST /me/players`, `POST /me/players/{id}/login`) and `POST /me/approvals/{id}/approve|deny`
  use `require_role(Role.PLAYER)`. A direct super_admin token gets `403 FORBIDDEN` from the route dependency. The service is
  never reached.
- **Admin path:** only through impersonation. The impersonated principal has `role=player` and `act=<ADMIN_USER_ID>`, so the
  fail-closed per-request audit (TASK-001 §3) records every action.
- **Exception:** `POST /me/players/{id}/login` also rejects an impersonated principal (`403 IMPERSONATION_FORBIDDEN`,
  `forbid_impersonation` in `src/api/deps.py`). The child's credentials would outlive the session, and later sign-ins with
  them carry no `act`.
- **Invariant:** `require_role` has no super_admin bypass, and none may be added. If a bypass were added, a direct admin
  action would act on a parent's dependents without an impersonation audit row.
- **Tests:** one e2e `403` per route for a direct super_admin token, and one success through an impersonated token, which
  asserts that the audit row exists. The child-login route has a `403` test for the impersonated token instead.

#### R-02. Trainer erasure requires an empty tenant

- **Check, in this order:** `404` → `403` (super_admin or self) → `409 ALREADY_ERASED` → for `role=trainer` only,
  `409 TENANT_NOT_EMPTY`. Parent and player erasure keeps the TASK-001 cascade to dependents and child logins.
- **Tenant occupancy** is three counts, read in one query:
  - `trainer_player_links` where `trainer_id = :id AND status = 'active'`.
  - `coach_profiles` where `trainer_id = :id AND is_active`.
  - `share_links` that can still be redeemed. Use the same predicate as redemption (active, not expired, not exhausted), defined
    once in the repository so the erase check and redemption cannot drift apart.
- **`details`:** `{"active_player_links": "<n>", "active_coaches": "<n>", "active_share_links": "<n>"}` (the envelope's
  `Mapping[str, str]` form). It contains counts only, with no player or coach ids or names (no PII, GDPR).
- **Race control (check-then-erase):**
  1. `erase` runs `UsersRepository.get_for_update(trainer_id)` (`SELECT … FOR UPDATE`) **before** it counts, in the same
     transaction that anonymises.
  2. Every path that creates tenant occupancy first takes `SELECT … FOR SHARE` on the trainer's `users` row and requires
     `status = active`. These paths are share-link redemption (player and coach), share-link creation, adding a trainer to a
     dependent, and coach activation.
  3. Why an explicit lock is needed: the FK insert into `trainer_player_links` takes only `FOR KEY SHARE` on `users`. The
     anonymising `UPDATE` changes no key columns, so it takes `FOR NO KEY UPDATE`, which does not conflict with `FOR KEY SHARE`.
     Without step 2, a redemption can commit a new link between the count and the anonymisation.
  4. Outcome under READ COMMITTED: if the redemption commits first, the count statement (which runs after the lock is acquired)
     sees the new link and erase returns `409`. If erase commits first, the redemption re-reads `status = deleted` after waiting
     and fails as `404 SHARE_LINK_INVALID`.
- **Operator sequence** (a runbook fact, not enforced by code): while the trainer is still `active`, impersonate the trainer and
  revoke share links and deactivate coaches, then exit impersonation, deactivate the trainer, and erase. R-04 blocks
  impersonation of an inactive trainer, so after deactivation the only way back is reactivate → impersonate. Ending player links uses `DELETE /trainer/players/{player_id}` (OI-02.1), so the sequence is: revoke share links, deactivate coaches, end player links, exit, deactivate, erase.
- **Trade-off:** blocking erasure is safer than cascading. A cascade would end other users' links and coach profiles as a side
  effect of one GDPR request, and could orphan paid future commitments (`ACTIVE_COMMITMENTS`). The cost is a manual
  multi-step procedure. Only OI-02.2 can still block it.

#### R-03. Approval expiry is enforced by time, the sweeper only cleans up

- **Unconfirmed charge:** any gateway failure on approve other than `PurchaseNotChargedError` (timeout included) commits `charge_unconfirmed_at` and answers `502`. While it is set, the row is
  never effectively expired (predicate, list, sweeper), and approve may be retried until `expires_at`
  (the gateway is idempotent by `approval_id`). A retry answered with `PurchaseNotChargedError` clears the marker.
  Deny, approve after `expires_at` and approve after the trainer link ended never charge: they call `PurchaseGateway.cancel`.
  `charged` records the row as approved (approve answers `200`, deny answers `409`). `not_charged` clears the marker: deny then
  denies, an overdue approve expires the row (`409 APPROVAL_NOT_PENDING`), an ended link answers `409`. An unknown answer keeps
  the marker and answers `502`. A marked row nobody retries stays `pending`; Epic-05 reconciliation must resolve it. A commit that fails after a successful call, or a cancelled request, still leaves
  no marker; Epic-05 reconciliation must cover it. Erasure still expires the row and keeps the marker for reconciliation.
- **Single predicate:** an approval is *effectively expired* when `status = 'pending' AND expires_at <= :now`. The boundary
  `expires_at == now` counts as expired. `:now` comes from `Clock` and is bound as a parameter. SQL `now()` is never used, so
  tests with the `Clock` fake are deterministic.
- **approve / deny flow (one transaction, `SELECT … FOR UPDATE` on the approval row):**
  1. Not found, or owned by another parent → `404`.
  2. `status != pending` → outcome `NOT_PENDING`.
  3. Effectively expired → set `status = expired`, `responded_at = NULL`, write audit `approval.expired` (actor = the caller,
     `metadata.trigger = "lazy"`) → outcome `NOT_PENDING`.
  4. Otherwise apply the decision. This includes the Epic-02/05 gateway call (`approve`), which runs only after the expiry check.
- **Commit-then-raise:** services own `async with session.begin()`, and an exception inside that block rolls back. The
  transaction block therefore **returns** an outcome value, and the service raises `DomainError(APPROVAL_NOT_PENDING)` **after**
  the block exits. The flip to `expired` is committed even though the response is `409`. Raising inside the block would undo
  the flip, and then every retry would repeat the flip and write a duplicate audit row.
- **Idempotency:** a retry with the same or a different `Idempotency-Key` finds `status = expired` and returns the same `409`.
  No special case is needed in the idempotency store.
- **Concurrency:** the row lock serialises the lazy flip, the sweeper and the 10-way parallel approve. Exactly one transaction
  sees `pending`. The others see the committed terminal status.
- **`GET /me/approvals`:** `status=pending` (the default) adds `expires_at > :now`. `status=expired` returns
  `status = 'expired' OR (status = 'pending' AND expires_at <= :now)`. The response maps an effectively expired row to
  `status = "expired"` through one pure function `effective_status(row, now)`, so a list never shows `pending` for a row that
  approve would reject. The GET does not write: reads stay side-effect free, and the sweeper persists the state.
- **Sweeper `expire_purchase_approvals` (5 min):** runs in batches of `UPDATE … WHERE id IN (SELECT id … WHERE status = 'pending'
  AND expires_at <= :now ORDER BY expires_at LIMIT 500 FOR UPDATE SKIP LOCKED) RETURNING id`, plus one audit row per id
  (`metadata.trigger = "sweeper"`, actor = system). `SKIP LOCKED` keeps the sweeper from waiting on an approve that holds the
  row lock. Any expiry notification uses the deterministic job id `notify_approval_expired:{approval_id}`, so the lazy path and
  the sweeper cannot send two emails.
- **Index:** `ix_purchase_approvals_parent_status_expires (parent_user_id, status, expires_at)` serves the list. The partial
  `ix_purchase_approvals_pending (expires_at) WHERE status = 'pending'` (TASK-001) serves the sweeper.

#### R-04. Impersonation target must be active

- **Check, in this order:** `404` → target `role = super_admin` → `403 CANNOT_IMPERSONATE_ADMIN` (unchanged) → target
  `status != active` (`pending`, `inactive`, `deleted`) → `409 TARGET_NOT_ACTIVE`. `TARGET_NOT_ACTIVE` replaces the TASK-001
  `INVALID_STATE_TRANSITION` for this endpoint. A dedicated code tells the admin UI that the fix is "reactivate or finish
  setup", not a retry.
- **During the session:** the impersonated token goes through the same per-request status check in `get_principal` (TASK-001 §1).
  If the target is deactivated or erased mid-session, the next request returns `401 UNAUTHENTICATED`. Deactivation deletes the
  principal cache after commit, so the 30 s staleness bound does not apply here. No lock is taken at session start: a
  deactivation that commits right after issue is caught on the first request.

**Security checklist (delta)**

- [x] AuthZ: no super_admin bypass in `require_role` (R-01). Admin parent actions are always inside an audited impersonation. Child-login creation is not available to an admin.
- [x] Erasure: tenant check under a row lock (R-02). `TENANT_NOT_EMPTY` details carry counts only.
- [x] State integrity: one expiry predicate shared by the read and write paths (R-03). The flip to `expired` is audited.
- [x] Deactivation stays absolute: inactive, pending and deleted users cannot be impersonated (R-04).

**Scalability checklist (delta)**

- [x] Occupancy counts use the existing `ix_tpl_trainer_status`, `ix_coach_profiles_trainer_active` and `ix_share_links_trainer`
  indexes. They run only on erasure (rare).
- [x] `FOR SHARE` on the trainer row in redemption is a shared lock. Concurrent redemptions do not block each other. They
  block only against erase and deactivate.
- [x] Sweeper uses `SKIP LOCKED` batches, so it adds no contention with interactive approve/deny.

**Open items handed forward**

- ~~OI-02.1 trainer-side link end~~ resolved 2026-12-15: option (a), `DELETE /trainer/players/{player_id}` (spec in `api-designer-spec.md`).
  It reuses the parent-unlink commitment port and rule (`ACTIVE_COMMITMENTS`), writes audit `trainer_link.ended`, and is reached
  by an admin only through an impersonated trainer token. No admin bulk mutation was added. Placement:
  `src/api/v1/trainer/routes.py` -> `TrainerPlayersController` -> `TrainerPlayersService.end_link` -> `TenancyRepository`.
- **OI-02.2:** a link blocked by `ACTIVE_COMMITMENTS` still blocks the trainer's erasure. Needs an Epic-02 policy (cancel path or
  grace period).
- `ErrorCode` gains 2 members (39 → 41). Any test that pins the catalogue size or the OpenAPI `responses` must be updated
  together with the change.

---

### [TASK-003] P3 admin phase: revisit of plan decisions D-05, D-06, D-08, D-10 (2026-12-16)

**Sources:** `tasks/TASK-003/writing-plans-plan.md` ("Decisions taken in this plan", Tasks 1, 11, 12),
`specs/api-designer-spec.md` "Module: Admin". D-01..D-04, D-07, D-09 and D-11 are accepted as written in the plan and are
not repeated. This section **replaces** the plan text of D-05, D-06, D-08 and D-10. "Plan deltas" lists the exact
changes the plan and code must take.

**Module placement (additions to the plan's file map)**

| Concern | Location |
|:---|:---|
| Status-change history + admin reason (D-10) | `src/models/identity.py` (`UserStatusChange`), `src/repositories/admin.py` (`add_status_change`), written by `AdminService._set_active` |
| Batched principal invalidation (D-08) | `src/services/principal_cache.py` (`invalidate_many`, one pipeline per chunk) |
| Tenant users whose cached context depends on a trainer (D-08) | `src/repositories/tenancy.py` (`tenant_user_ids`, active links / active coaches only) |
| Reason scrubbing on erasure (D-10) | `src/repositories/erasure.py` (`scrub_reasons`), called by `ErasureService.erase` |
| Erasure-ledger purge (D-06) | `src/jobs/identity_jobs.py` (`purge_erasure_ledger`, nightly cron in `WorkerSettings.cron_jobs`), `src/repositories/erasure.py` (`delete_past_retention`) |

#### D-05. Status transition table: accepted, check order aligned

| From \ action | deactivate | reactivate |
|:---|:---|:---|
| `active` | -> `inactive` | `409 INVALID_STATE_TRANSITION` |
| `inactive` | `409 INVALID_STATE_TRANSITION` | -> `active` |
| `pending` | `409 INVALID_STATE_TRANSITION` | `409 INVALID_STATE_TRANSITION` |
| `deleted` | `409 USER_ERASED` | `409 USER_ERASED` |

- **Check order:** `404` -> `403 FORBIDDEN` (target `role = super_admin` or target is the caller) -> `409 USER_ERASED` ->
  `409 INVALID_STATE_TRANSITION`. Same order as erasure (R-02) and impersonation (R-04): authorisation before state.
  The plan checks `deleted` first. The outcome is the same today (a super_admin cannot be erased), but one order across
  all admin lifecycle endpoints keeps the error contract predictable.
- **Why `pending` is excluded:** `users` has no column that records whether the account was ever activated. If `pending`
  could become `inactive`, reactivate could not tell whether to return to `pending` or `active`. Returning to `active`
  would produce an active trainer who never set a password. The way to stop a wrongly sent invite is `DELETE
  /admin/users/{id}`: a pending trainer has an empty tenant, so R-02 passes, and erasure is the correct GDPR action for an
  account the recipient never accepted.
- **Why super_admin/self are excluded:** an admin cannot lock themselves out, and admins cannot deactivate each other
  through the API. super_admin lifecycle stays an operator action (DB/CLI), which keeps at least one admin reachable.
- **Concurrency:** `get_for_update` on the target row serialises deactivate, reactivate, erase and impersonation start.
  `FOR SHARE` on occupancy-creating paths (R-02) also blocks new tenant links while a trainer deactivation is in flight.
- **Idempotency:** a repeated deactivate returns `409`, not `200` (spec catalogue: "deactivate an inactive user"). Clients
  treat `INVALID_STATE_TRANSITION` with the expected status in `GET /admin/users/{id}` as success.
- **CONFIRM (spec owner), narrowed:** the table above is now the architecture rule. The only open product question is
  that deactivating a parent does **not** deactivate their child logins. Child logins are separate principals. Erasure
  cascades to dependents (FR-024), deactivation does not (FR-023 says nothing). If the product wants a cascade, it is a
  separate change.

#### D-06. Erasure retention: configurable, stored per row, and actually purged

- **Value:** `legal_retention_until = erased_at.date() + Settings.erasure_retention_years`, computed once at erasure
  and **stored on the row**. A later settings change does not move dates that were already written.
- **Default `7` stays a placeholder** until the DPO confirms it. `Settings` validates `1 <= erasure_retention_years <= 10`,
  so a typo cannot set 0 or 70 years.
- **The plan is missing a purge, and it is added here:** without one, `legal_retention_until` is a label and the ledger
  keeps pseudonymous personal data forever (`original_email_hash` is an HMAC of the email, so anyone who holds
  `hash_salt` can confirm a guessed email). Nightly `purge_erasure_ledger` runs
  `DELETE FROM user_erasures WHERE legal_retention_until < :today` (`:today` from `Clock`), in batches of 500. Erasure is
  rare, so no index is needed.
  **Changed by G-1:** a row past retention is kept while `objects_purged_at IS NULL`. Without an `ObjectStorage`
  adapter that is every row, so none is purged.
- **Lower bound for the DPO decision:** retention must be at least as long as the database backup retention. After a
  backup restore, the ledger (`original_user_id`) is the only list of users who must be erased again. Add this as a
  runbook step: "after restore, re-run erasure for every `user_erasures.original_user_id`".
- **Hash key separation (low cost, new code):** compute `original_email_hash` with a key derived from `hash_salt` for this
  purpose only (HKDF `info=b"erasure-email"`), not the same key as the IP/UA HMAC. Then a leaked IP-hash key does not
  also confirm erased emails. The test in Task 12 changes in the same commit.

#### D-08. Tenant cache invalidation by user id: accepted, with three corrections

- **Why the spec wording cannot be followed literally:** `PrincipalCache` is one hash `principal:{user_id}` per user
  (TASK-001 §1), so no `principal:*:{trainer_id}` keys exist. A `SCAN` by pattern is O(keyspace) and does not work in
  Redis Cluster. Invalidation by id is the correct mechanism.
- **Correctness does not depend on invalidation.** `TenancyRepository.player_trainer_ids` and `coach_trainer_id` already
  require the trainer `users.status = active`, so the next DB load after the 30 s TTL returns `context_valid = false`.
  Invalidation makes the change take effect on the next request (the plan's e2e test needs that). Without it the
  NFR-006 30 s bound still holds.
- **Correction 1, scope:** `tenant_user_ids` returns only users whose cached context can change: owners and child logins
  of profiles with `trainer_player_links.status = active AND player_profiles.is_active`, plus `coach_profiles.is_active`
  coaches, plus the trainer. Ended links and inactive coaches already cache `context_valid = false` and are unaffected
  by trainer status, so the plan's "any link status" adds only work. Read the ids inside the transaction, after
  `get_for_update` on the trainer. R-02 `FOR SHARE` stops new links from appearing between that read and the commit.
- **Correction 2, cost:** the plan's `invalidate_many` makes one Redis round trip per user. Use one
  `pipeline(transaction=True)` per chunk of 500 users, each user getting `INCR principal_gen`, `EXPIRE`, `DEL principal`
  in that order. The generation guard (TASK-001 §1) needs only per-user order, which the pipeline keeps. A tenant of
  10 000 users costs 20 round trips, not 10 000.
- **Correction 3, failure after commit:** invalidation runs after the commit. A `RedisError` there must not turn a
  committed deactivation into a `500` (a client retry would then get a misleading `409 INVALID_STATE_TRANSITION`).
  Catch `RedisError` only, log `principal_cache.invalidate_failed` with `user_count` and `trainer_id` (no other ids),
  and return `200`. The 30 s TTL is the fallback bound. The same applies to reactivate (users regain access within
  30 s at worst).

#### D-10. Admin reason text: never in `audit_log`

- **Conflict found:** `audit_log` is append-only (TASK-001 §3: the app role has `INSERT, SELECT` only). Free admin text
  ("parent <NAME> complained, phone <PHONE_NUMBER>") in `metadata` cannot be scrubbed when that person is later erased.
  That breaks FR-024 ("no plaintext copy survives in any table") and the GDPR scan test. This is a structural problem,
  not a DPO preference, so the plan's option "reason in `audit_log.metadata`" is **rejected**.
- **Decision:** free text lives only in mutable tables that erasure can scrub. `audit_log.metadata` holds only a reference
  and a flag.

| Action | Free text stored in | `audit_log.metadata` |
|:---|:---|:---|
| deactivate / reactivate | new `user_status_changes.reason` | `{"status_change_id": "<uuid>", "reason_provided": "true"\|"false"}` |
| impersonation start | `impersonation_sessions.reason` (already in plan) | `{"session_id": "<uuid>"}` |
| erasure | `user_erasures.reason` (already in plan) | `{"erasure_id": "<uuid>", "reason_provided": ...}` |

- **`user_status_changes`** (migration 0004): `id UUID PK (uuid7)`, `user_id UUID FK users RESTRICT`,
  `actor_user_id UUID FK users RESTRICT`, `from_status`, `to_status` (`user_status` enum), `reason VARCHAR(500) NULL`,
  `occurred_at TIMESTAMPTZ`. Index `(user_id, occurred_at)`. FKs are safe because users are anonymised in place and
  never deleted. The row is written in the same transaction as the status change and the audit row. It also gives the
  admin detail view a status history without parsing audit metadata.
- **Scrubbing on erasure of user X** (same transaction as the anonymisation):
  `user_status_changes.reason = NULL WHERE user_id = X` and `impersonation_sessions.reason = NULL WHERE target_user_id = X`.
  `impersonation_sessions.reason` therefore becomes `NULL`-able in migration 0004 (the API still requires
  `min_length=5` at request time). `user_erasures.reason` for X is kept: it is the justification of the erasure record
  itself, and the D-06 purge removes it.
- **Email addresses (01.13#7):** `user_email_history` (migration 0011: `user_id`, `email CITEXT`, `replaced_at`) records
  each address replaced by a confirmed email change. Erasure redacts every known address in all three reason columns,
  including other users' rows, then deletes the history rows. An earlier address now held by another account keeps its
  share links.
- **Accepted residual risk:** a reason that names user X by something other than a known email address, or that is typed
  after X is erased, is not found. This cannot be
  detected mechanically. Controls: the admin UI labels the field "no personal data", length is capped at 500, and the
  rows stay readable only through admin endpoints (never in logs: structlog redaction covers the `reason` key).
- **Fallback if the migration change is refused:** store only `reason_provided` and drop the text. That loses the
  accountability information the field exists for, so it is the second choice.

**Plan deltas (for `tasks/TASK-003/writing-plans-plan.md`; apply before or during implementation)**

1. Task 1: add `UserStatusChange` + table `user_status_changes`; `impersonation_sessions.reason` nullable; add the table to
   `_EXPECTED_TABLES` and to the test `TRUNCATE` list.
2. Task 2: `erasure_retention_years` validated `1..10`; add `JobName.PURGE_ERASURE_LEDGER`.
3. Task 11: check order 403 before `USER_ERASED`; `tenant_user_ids` active-only; chunked `invalidate_many`; catch
   `RedisError` after commit; write `user_status_changes`; the e2e test asserts audit metadata
   `{"status_change_id": <id>, "reason_provided": "true"}` and the reason on the `user_status_changes` row, instead of
   `{"reason": "abuse report"}`. Add a unit test: `invalidate_many` with a Redis error is logged and does not raise
   out of `_set_active`.
4. Task 12: HKDF-separated key for `original_email_hash`; scrub reasons (D-10); the GDPR "no plaintext email" scan also
   seeds a reason that contains the email and asserts it is gone after erasure.
5. Task 13 (or a new task): `purge_erasure_ledger` nightly cron + integration test with `FrozenClock` at the boundary
   (`legal_retention_until == today` is kept, `< today` is deleted).

**Security checklist (delta)**

- [x] AuthZ: super_admin and self cannot be deactivated or reactivated through the API (D-05).
- [x] GDPR: no free text in append-only storage. Reasons are scrubbed on erasure of the target (D-10).
- [x] GDPR storage limitation: the erasure ledger is purged at `legal_retention_until` (D-06). Changed by G-1: rows whose stored objects are not purged are kept.
- [x] Key separation: the erasure email hash does not share a key with the IP/UA HMAC (D-06).

**Scalability checklist (delta)**

- [x] Trainer deactivate: one indexed id query (`ix_tpl_trainer_status`, `ix_coach_profiles_trainer_active`) and
  `ceil(n / 500)` Redis round trips after commit (D-08).
- [x] Redis outage does not fail a committed admin action. The 30 s TTL is the bound (D-08).
- [x] Ledger purge and reason scrub touch only rows of erased users. Both are rare operations.

**Open items handed forward**

- **CONFIRM (DPO):** retention years for `user_erasures` (default 7, must be >= backup retention); acceptance of the
  D-10 residual risk (third-party names inside a reason).
- **CONFIRM (spec owner):** no deactivation cascade from a parent to child logins (D-05).
- **API spec deltas (`/api-designer`):** deactivate/reactivate add `403 FORBIDDEN` (super_admin target or self); replace
  "deletes `principal:*:{trainer_id}` keys" with "invalidates the principal cache of the trainer and of every user with an
  active link or coach profile under it"; document that `reason` is stored outside the audit log.
- OI-03.1 (object purge, see the P2 section for the avatar prefix), OI-02.2 and the R-01 deferred route tests are unchanged.

### [TASK-003] P3 admin phase (2026-12-16)

Decisions D-01..D-11 live in `tasks/TASK-003/writing-plans-plan.md` ("Decisions taken in this plan"); D-05, D-06, D-08 and D-10 are
the revised versions above. Not repeated here.

| Concern | Location |
|:---|:---|
| Admin directory, detail, PATCH, provisioning, status changes | `src/services/admin.py`, `src/repositories/admin.py`, `src/api/v1/admin/` |
| Impersonation start/exit, session check per request | `src/services/impersonation.py`, `src/repositories/impersonation.py`, `get_principal` in `src/api/deps.py` |
| Fail-closed per-request audit and `X-Impersonated-By` | `src/api/impersonation.py` (HTTP middleware) |
| GDPR erasure, ledger | `src/services/erasure.py`, `src/repositories/erasure.py` |
| Impersonation expiry sweeper, ledger purge | `src/jobs/identity_jobs.py` (cron in `src/jobs/worker.py`) |

**Runbook:** after a database restore, re-run erasure for every `user_erasures.original_user_id`; `erasure_retention_years` must be at
least the backup retention.

**Open:** OI-03.1 (avatar/logo object purge, follow-up job, see the P2 section); retention period (DPO); D-05 cascade to child logins (spec owner);
D-10 residual risk of a third-party name inside a reason (DPO);
child erasure (01.13#1) anonymises the dependent profile the parent manages (DPO confirmation pending). NFR-003
`EXPLAIN` on 10 000 users is a manual check, not run in CI.

**Open for Epic-04:** trainer erasure leaves `content_items.title` and `body` unchanged, and the application role has
only `SELECT` on the table. The write API must define how trainer erasure treats authored content.

**Lock order:** erasure of a child login and dependent delete both lock the parent's `users` row first, so they
serialise instead of deadlocking.


### [TASK-001] P2 tenancy, profile graph and onboarding (2026-12-24)

**Sources:** decisions `P2-D1..D25` in `tasks/TASK-001/writing-plans-plan-p2.md` (not repeated here). HTTP contract:
`api-designer-spec.md`.

**Data model** (migration `0002_profile_graph`)

| Table | Holds | Invariant enforced by the database |
|:---|:---|:---|
| `trainer_profiles` | tenant root, keyed by the trainer's `user_id` (P2-D10) | unique `slug`; tenant tables reference it by `trainer_id` |
| `coach_profiles` | coach membership of one tenant | one active row per user (`uq_coach_one_active_trainer`, P2-D3) |
| `player_profiles` | own and dependent players; `owner_user_id`, optional `login_user_id` (P2-D9) | one own profile per user; unique `login_user_id` |
| `trainer_player_links` | player to trainer, `active` or `inactive` | unique `(trainer_id, player_profile_id)`; a re-link reactivates the row |
| `share_links`, `share_link_events` | invitations and their `opened` / `registered` events | unique `code`; CHECK on the shape of each kind and on `use_count` |
| `availability_windows` | weekly local windows per subject (P2-D1, D2) | GiST exclusion, no overlap of half-open ranges |

**Tenancy rules**

- A player context comes from an active link on the own profile, or for a child login on the profile it logs in as.
  Links on dependents alone give the parent no context (P2-D11). Redemption links only the listed profiles, so a parent
  who wants a context must list the own profile (changed 2026-12-29). A coach context comes from the active coach row. The
  trainer user must be `active`. `TenantContextService` is the single place that decides this.
- Tenant routes take `trainer_id` from `require_tenant_scope` only. Another tenant's row is `404`.
- Occupancy-creating paths lock the trainer row `FOR SHARE` (TASK-002 R-02). Anonymous redemption locks trainer, then
  share link. Signed-in redemption locks the redeeming user, then trainer, then share link.
- The one public cross-tenant profile read is `GET /public/coaches/{coach_id}` (opt-in `is_public`, FR-043).

**Switch-context sequence** (one transaction)

1. `require_role(PLAYER, COACH)` admits the caller.
2. Load the user (must be `active`), then validate the link to the requested trainer: `404 CONTEXT_NOT_LINKED`.
3. Rotate the presented refresh token. It must belong to the caller's family (`fid`). The successor stores the new
   `trainer_id`.
4. A grace replay whose successor holds a different tenant is `401 REFRESH_INVALID`, not a retry.
5. A real change of tenant writes audit `auth.context_switched`.
6. Commit, then raise any error, so that a reuse-triggered family revocation persists.

**Account rules**

- Email change locks the user row, then the one-time token. Restrictions, limits and revocation: P2-D20..D23.
- A dependent's login is a separate `users` row (P2-D7). Removing the dependent disables it and revokes its families.

**Ports**

| Port (`core/ports.py`) | Production adapter today | Rule for a real adapter |
|:---|:---|:---|
| `ObjectStorage` | `S3ObjectStorage` when `S3_BUCKET` is set, else `UnconfiguredObjectStorage` (`502 NOT_AVAILABLE`) | a presigned upload must not overwrite an existing object; raise `ObjectStorageError` on failure |
| `RsvpGateway` | `NoCommitmentsRsvpGateway`; `LocalRsvpGateway` with `LOCAL_COMMERCE_ENABLED` | returns blocking RSVP ids; called without locks and again under the link lock (01.04#3), so it must only read, take no identity locks and see committed bookings; bounded to 3 s by `CommitmentGuard` |

Adapters present in `src/integrations/` are `arq_queue.py`, `console_email.py`, `s3_storage.py`,
`local_commerce.py` and `stub_gateways.py`. The `smtp_email` module named in the core decisions above is not written yet.

**Local commerce adapter** (`LOCAL_COMMERCE_ENABLED=true`; a ledger that moves no money)

- `LocalPurchaseGateway` joins the caller's transaction inside a savepoint, so booking and approval commit or roll back
  together (01.05#4); without a caller transaction, and `LocalRsvpGateway` always, it uses its own session. If the
  gateway timeout cancels a query on the shared connection the request fails with 5xx and nothing is booked. `approval_id` is the idempotency key; `cancel`
  writes a tombstone so a late `complete` cannot book.
- `rsvps` has **no foreign keys**: cancellation tombstones have no player or event.
- Each unlink holds two pooled connections during the check under the lock (request and `LocalRsvpGateway`). With the
  default pool (5 + 10 overflow), more than about 7 concurrent unlinks in one process wait. An approval uses one
  connection. Accepted for a stand-in.
- Off by default. `Settings` refuses the flag when `ENVIRONMENT` is `production` or `prod`.
- A direct booking holds the owner, child profile and link rows `FOR UPDATE` across the gateway call, rechecks the
  token approval setting of a child, and writes
  `rsvp.booked` in that transaction, which the adapter joins. A real Epic-02 adapter that commits separately must keep
  `complete` idempotent (a retry then writes the missing audit row) and take no lock that needs those rows.

**Avatar storage and purge (OI-03.1)**

- Every avatar key of a user is under `avatars/{user_id}/`. Confirm calls `describe`, then `scan`, outside any
  transaction, and saves the key under the user and profile row locks.
- The purge job for erased users must delete **by the prefix `avatars/{user_id}/`**, not by the stored key: erasure
  clears `avatar_key`, a failed delete after replacement leaves objects no row refers to, and unconfirmed uploads never
  had a row. Run it for every erased user id, child logins included.
- `ObjectStorage` has no list or delete-by-prefix operation. The purge task must add one to the port.

### [TASK-001] P4 approvals, child restrictions and branding (2026-12-28)

**Sources:** decisions `P4-D1..D10` in `tasks/TASK-001/writing-plans-plan-p4.md` (not repeated here). HTTP contract,
logo limits and SVG rules: `api-designer-spec.md`. Expiry: TASK-002 R-03 above.

**Data model** (migrations `0005_child_branding`, `0006_approval_charge_unconfirmed`)

| Table | Holds | Invariant |
|:---|:---|:---|
| `purchase_approvals` | one purchase a child asked for | exactly one positive amount (cents or tokens); one open row per player and subject; `charge_unconfirmed_at` blocks expiry (P4-D2) |
| `idempotency_keys` | stored `200` response per principal and key | kept at least 24 h, until the next nightly purge; also purged on erasure (P4-D5, D6) |

`trainer_profiles` also gains the branding columns; colours are checked by the database.

**Lock order for approvals.** The parent user row is always first, as in erasure.

- Decide (approve, deny): parent user -> idempotency key -> approval -> trainer (`FOR SHARE`) -> link. Deny takes
  no trainer lock.
- Request: parent user -> player profile -> trainer (`FOR SHARE`) -> link -> pending approval.

The parent row stays locked during the gateway call (bounded to 5 s).

**Adapter rules**

| Port | Rule | Until the adapter exists |
|:---|:---|:---|
| `PurchaseGateway` (Epic-02/05; local ledger outside production) | `complete` idempotent by `approval_id`; an external adapter does not use the caller's database session (the local ledger joins it); `PurchaseNotChargedError` only when nothing can have been charged; after `cancel` answers `NOT_CHARGED`, `complete` must refuse | approve is `502`, deny works |
| `CampSubmissionReader` (Epic-08) | the payload is undefined, so it only answers whether a submission is readable; registration still refuses (P4-D9) | `502` |
| `ObjectStorage.read` / `write` | `read` returns at most `max_bytes`; keys under `uploads/` are never public; `avatars/` holds unvalidated bytes until confirm, so no public read of that prefix (`url_for` returns an expiring signed URL for a confirmed avatar); serve SVG with `Content-Security-Policy: default-src 'none'`; a presigned upload cannot overwrite | logo upload is `502`, `logo_url` is `null` |

**Logo publishing.** Only validated bytes reach a public key (`logos/{trainer_id}/`), one new key per attempt, so a
failed attempt removes only its own object. No database lock is held during storage I/O; the trainer row is locked
and the previous `logo_key` compared when the new key is saved. SVG parsing runs off the event loop, two at a time
per process.

**Branding cache.** Redis `public_branding:{slug}`, 300 s, deleted on branding change, logo publish and erasure, not
on deactivation (P4-D10; H-2 below changes this). Misses are not cached; a Redis failure falls back to the database.

**Before camp conversion can be built** (Epic-08 and product owner): payload; proof of ownership (a bare
`camp_submission_id` on a public route is a non-expiring bearer credential to personal data, including minors';
a single-use expiring token mailed to the submitter is required); acceptance criteria; consent and retention.

### [TASK-001] Epic-01 audit gap fixes (2026-12-28)

**Status:** implemented (NFR-001 and NFR-004 load targets not met on the development host). Approve now notifies the child
(supersedes P4-D4). **Sources:** decisions `GAP-D1..D7` and Tasks 1-11 in
`tasks/TASK-001/writing-plans-plan-gaps.md` (not repeated here). The plan is accepted except for the changes below. Where
the two differ, this section wins; "Plan deltas" lists the exact edits.

**Module placement (additions)**

| Concern | Location |
|:---|:---|
| Object key prefixes per user | `src/core/object_keys.py`; the only place that builds `avatars/`, `logos/`, `uploads/logos/` prefixes |
| Delete by prefix | `ObjectStorage.delete_prefix` in `src/core/ports.py` |
| Object purge job, nightly sweep, token purge | `src/jobs/identity_jobs.py`, crons in `src/jobs/worker.py` |
| Expired-token signal | `ExpiredTokenError` in `src/core/security.py`; read only by `get_principal` and the impersonation middleware |
| Verification gate for purchases | `ApprovalService` (service rule, not a route dependency) |

#### G-1. Object purge is tracked per erasure (changes GAP-D1)

- **Problem with a 7-day window:** the sweep forgets a user after 7 days. A store outage longer than that leaves personal
  data behind, and only an old log line shows it.
- **Decision:** `user_erasures.objects_purged_at TIMESTAMPTZ NULL` (migration 0007). The sweep selects rows where it is
  `NULL`, in batches. Existing rows start as `NULL`, so earlier erasures are covered without a one-off script.
- **Order:** `last_purge_attempt_at ASC NULLS FIRST, erased_at` (0007). The sweep stamps a row before it calls the store, and
  one run takes each row once. Rows that always fail go behind the others and cannot starve them.
- **Ledger retention:** `purge_erasure_ledger` keeps a row past `legal_retention_until` while `objects_purged_at IS NULL` and
  logs `erasure_ledger.kept_unpurged` with the count, because the row is the only record of the leftover files (changes D-06).
- **Who sets it:** only the sweep, after all three prefixes are deleted, and only when `erased_at <= now - 1 h`. A URL
  presigned just before erasure works for 10 min, so the immediate job can finish before a late upload. It deletes but never marks.
- **Guard:** `purge_erased_objects` first checks that a `user_erasures` row exists for the id and skips otherwise. A
  destructive job must not trust a Redis argument alone (section 4: every job checks a guard in state).
- **Storage I/O runs with no transaction open**, 30 s per prefix. The sweep continues past one failed user and stops after
  3 consecutive failures, so an outage does not use up the 300 s ARQ job timeout.
- **Store not configured** (`NOT_AVAILABLE`): log one warning and stop, with no retry and no dead letter. Nothing can have
  been uploaded through this service without an adapter. The rows stay `NULL` and are swept once the adapter ships.
- **Monitoring:** alert on rows with `objects_purged_at IS NULL` older than 48 h once an adapter exists.

#### G-2. Expired impersonation tokens (Task 2 accepted, with a bound)

- `ExpiredTokenError` is raised only after the signature, `kid` and claims are verified. It is a `DomainError` with the
  same code and message as any other `401`, so other callers do not change.
- **No bound on audit writes (01.07#5):** every request carrying a verified `act` token is audited, whatever the
  token's age. Accepted risk: a leaked old token can add rows to the append-only `audit_log` without a rate limit. An
  expired token never reaches a handler as an authenticated caller.
- **Precedence:** for an expired token the session state decides the code, also when the target was deactivated. An
  unexpired token keeps the R-04 behaviour (`401 UNAUTHENTICATED`).

#### G-3. Token purge must not disturb live refreshes (changes Task 4)

- **Reuse detection is unaffected:** a row is deleted 7 days after `expires_at`, and an expired token is already a plain `401`.
- **Row selection uses `FOR UPDATE SKIP LOCKED`**, as the R-03 sweeper does. Otherwise the purge can wait on, or deadlock
  with, a refresh or family revocation, and PostgreSQL may abort the user's request.
- **Predecessors too:** the purge nulls `successor_id` on rows that point at a deleted one. It locks them with `SKIP LOCKED`
  as well, and leaves a successor for the next run when its predecessor is locked.
- **`clear_stale_grace` runs in batches of 500**, one transaction each. The first run touches every row consumed so far, and
  one large `UPDATE` would hold those locks until it ends.
- **Indexes on `refresh_tokens` (0007):** `successor_id` (self-FK check), `expires_at`, and partial `(consumed_at) WHERE
  grace_ciphertext IS NOT NULL`. The partial index stays at about one day of rotations. Cost: extra index writes per rotation.
  `one_time_tokens` gets none: the purge keeps that table small.

#### G-4. Verification gate (GAP-D3, narrowed)

- The gate reads `is_email_verified` from the parent row already locked by the service, not from the principal cache (30 s stale).
- **No exemption for a row with `charge_unconfirmed_at`.** The plan says such a row "only settles an earlier charge", but
  approve before `expires_at` calls `complete` again, which can make the first charge. An unverified parent can still
  settle the row with deny, which only calls `cancel`.
- On the direct-charge path the caller is the child, who cannot verify the parent's email. The error keeps
  `EMAIL_NOT_VERIFIED`, but its message names the parent.
- **Rule for Epic-02/05:** `ApprovalService` covers child purchases only. Their own purchase endpoints must gate adult
  callers with the same code (BR-012).

#### G-6. A signup locks the shared link row last (NFR-004)

- Every new player of a trainer uses one static link row. `register` locks the trainer (`FOR SHARE`, R-02 order), reads the
  link unlocked, writes the account, then runs `claim_use` as its last statement. That `UPDATE` re-checks that the link is
  redeemable, so a failure rolls the whole signup back. The row stays locked from that update to the commit.
- A coach invite is single use with one invitee. It keeps the early lock, so a duplicate still gets `SHARE_LINK_INVALID`.
- `lock_redeemable` uses `FOR NO KEY UPDATE`: the foreign key locks of running signups cannot starve a redeem.

#### Load results (2026-12-28): NFR-002 and NFR-003 are met, NFR-001 and NFR-004 are not

**Host:** Intel Core Ultra 5 225H, 14 logical CPUs, 24 GB, WSL2. PostgreSQL 16 and Redis 7 in containers, k6 and Uvicorn on the
same host, other containers running. Production argon2 parameters (64 MiB, t=3, p=4) unless stated. Single runs, so
treat differences below about 20 % as noise.

**Argon2 alone** (verify, threads in one process): 23, 36, 44, 43, 43 per second at 1, 2, 4, 8, 14 threads. CPU time per hash
grows from 56 ms to 212 ms. The likely cause is memory bandwidth (not measured).

| NFR-001, login (target p95 < 300 ms at 50 RPS) | Workers / `hashing_concurrency` | p95 | Achieved |
|:---|:---|:---|:---|
| 10 RPS | 8 / 4 | 76 ms | 10 RPS |
| 25 RPS | 8 / 4 | 95 ms | 25 RPS |
| 40 RPS | 8 / 4 | 3.44 s | 38.6 RPS |
| 50 RPS | 14 / 4 | 3.87 s and 4.36 s | 37.5 and 35.1 RPS |
| 50 RPS | 14 / 1 | 10.62 s | 36.8 RPS |
| 50 RPS | 8 / 1 | 7.77 s | 36.2 RPS |

Cause: 50 RPS is above the hash rate of this host. More workers or a lower `hashing_concurrency` do not raise it.

| NFR-002 and NFR-003 (8 workers, one run, 10 000 users) | Load | Target p95 | p95 |
|:---|:---|:---|:---|
| NFR-002, `GET /me` | 50 RPS | < 100 ms | 13.6 ms |
| NFR-002, `GET /me/players` | 50 RPS | < 200 ms | 11.0 ms |
| NFR-003, `GET /admin/users?limit=50` (first page) | 4 RPS | < 500 ms | 13.8 ms |

The NFR-003 index check reads `ix_users_created_at_id` with an index scan (0.1 ms execution).

| NFR-004, registration (target p95 < 400 ms, 100 concurrent, 1000 signups) | Workers | p95, two runs | Signups/s, two runs |
|:---|:---|:---|:---|
| Early link lock | 8 | 6.97 s and 11.02 s | 29 and 29 |
| Early link lock, cheap hash (8 KiB, t=1, diagnostic) | 8 | 10.47 s and 11.19 s | 67 and 64 |
| G-6 | 8 | 5.67 s and 6.52 s | 36 and 32 |
| G-6, cheap hash (diagnostic) | 8 | 1.57 s and 1.50 s | 145 and 151 |

All four rows come from one session on the same worker count. "Early link lock" is `registration.py` and
`share_links.py` as of `69c1fde`, the rest of the code being equal.

Two causes. (1) The link row lock: with the early lock, nearly every sampled wait in `pg_stat_activity` was on `share_links`.
G-6 shortens it, but updates of one counter row still run one at a time, and waits on that update remain. (2) Hashing: 100
concurrent signups at 43 hashes/s take about 2.3 s each, so 400 ms is out of reach on this host whatever the lock does. It
needs at least 250 hashes/s.

**Open (product owner):** accept other targets, or name the production hardware and repeat both runs there. If the counter
row is still the limit then, the next step is to derive `use_count` from `share_link_events` for links without `max_uses`.

#### G-5. Boundaries that expose less

- `RsvpGateway` returns the blocking RSVP **ids** (`future_paid_commitment_ids`), published with the count
  (changed 2026-12-29; replaces the count-only rule GAP-D5).
- `COACH_ALREADY_ASSIGNED` names the trainer only to the coach concerned (redemption), never to the inviting trainer.
- A dependent's inherited `share_link_id` (GAP-D6) records origin, not a redemption. Conversion figures come from
  `share_link_events` and `use_count`, never from counting `trainer_player_links`.
- The website rule (URL type, 255 characters) is one shared type in `src/api/v1/common/schemas.py`, used by provisioning and branding.

**Security checklist (delta)**

- [x] GDPR erasure covers stored files, with proof per user (G-1)
- [x] Destructive job validates its target in the database (G-1)
- [x] Audit log cannot be grown without limit by an expired token (G-2)
- [x] No charge for an unverified parent, retries included (G-4)

**Scalability checklist (delta)**

- [x] All purges are batched, one short transaction per batch (G-3)
- [x] No object store call holds a database lock or connection (G-1)
- [x] NFR-001..004 are measured with k6 against a disposable database, not in CI (Task 10)

**Deployment:** migration 0007, then the worker, then the API. An old worker drops the unknown job, and the sweep recovers it.
Rollback: 0007 downgrades cleanly but loses `objects_purged_at` and `last_purge_attempt_at`; the next upgrade sweeps every erased user again, which is safe.
0007 uses plain `CREATE INDEX`, which blocks writes to `refresh_tokens`; build concurrently if the table is already large.

**Plan deltas (for `tasks/TASK-001/writing-plans-plan-gaps.md`)**

1. Task 1: replace `_OBJECT_SWEEP_WINDOW` and `erased_user_ids_since` with the `objects_purged_at` query and mark (G-1); add
   the ledger guard, so its unit test must seed a `UserErasure`; handle `NOT_AVAILABLE` separately from `ObjectStorageError`
   and `TimeoutError`. Replace the "recent erasures" test with: marked after 1 h, not marked before, retried after a failure.
2. Task 2: add the audit bound and a test that a token past it is `401` with no audit row.
3. Task 4: `SKIP LOCKED`, batched `clear_stale_grace`, the partial index; 0007 also adds the column. Task 1 needs that
   column, so create 0007 in Task 1 or run Task 4 first.
4. Task 5: reuse the shared website type instead of a second validator.
5. Task 6: drop the `charge_unconfirmed_at` condition; name the parent in the direct-charge message; test that an unverified
   parent cannot retry a marked row.
6. Task 8c: port returns `int`.
7. Task 10: use a dedicated Redis database, so the flush between runs cannot touch other data. Dockerised k6 needs
   `--network host`, otherwise `X-Forwarded-For` is not trusted.
8. Release notes: remove the one-off sweep, no longer needed (G-1).

**Open items handed forward**

- **CONFIRM (product / DPO):** child-editable fields (GAP-D2); verification gate scope (GAP-D3).
- **CONFIRM (DPO):** a `user_erasures` row, with its email hash, stays past `legal_retention_until` until the user's files
  are purged (G-1). Without an `ObjectStorage` adapter this is every row.
- **API spec deltas (`/api-designer`):** listed in plan Task 11.
- OI-03.1 is closed when Task 1 ships; the `ObjectStorage` adapter is `s3_storage.py`.

### [TASK-001] Admin coach availability and generated OpenAPI error codes (2026-12-28)

**Status:** implemented. **Sources:** decisions `D3..D5`, Tasks 2 and 4 of
`tasks/TASK-001/writing-plans-plan-epic01-remaining.md` (not repeated here). Both tasks are accepted with the changes below.
Where the two differ, this section wins; "Plan deltas" lists the edits.

**Module placement (additions)**

| Concern | Location |
|:---|:---|
| Admin read of a coach's week | route in `src/api/v1/admin/routes.py`; `AvailabilityService.get_coach_week` |
| Guard error codes in the schema | `src/api/openapi.py`, installed by `create_app` |

#### A-1. `GET /admin/users/{user_id}/availability`

- **Separate admin route, no role bypass.** `/trainer/coaches/{coach_id}/availability` stays trainer-only (TASK-002 R-01).
- **Guard:** `require_admin`, as on every `/admin` route. An impersonated token gets `403 IMPERSONATION_FORBIDDEN`.
- **Identifier:** `users.id`, as in the rest of `/admin/users`. The trainer route takes `coach_profiles.id`. Windows are
  stored by the coach's user id, so no extra lookup is needed.
- **Status codes (closes D4):** a wrong role is `403` (FR-013); a user who is not an active coach is `404`. FR-041 says
  "anyone else gets 404", which contradicts FR-013; FR-013 is followed because the whole permission matrix uses it.
- **"Active coach" means `coach_profiles.is_active`, not `users.status`.** A suspended coach's week stays readable, as it is
  for the trainer. A former or erased coach is `404`.
- **`get_coach_week` is not tenant-scoped.** Only an admin route may call it. The route guard test enforces `require_admin`
  on `/admin` paths, but nothing stops another router from calling the method, so its docstring must say so.
- No audit row, as for other direct admin reads. No migration or index: one lookup by user and one by subject.

#### A-2. Error codes derived from guards

- **Decision:** a guard's codes are declared once, in `GUARD_CODES`, and found through the route's dependency tree. Codes
  raised by services stay in the route's `error_responses(...)`: the tree cannot show them.
- **The `description` of an error response is data:** a comma-separated list of `ErrorCode` names. Free text raises
  `ValueError` when the schema is built. This is intended; the schema unit test fails in CI.
- **A failed build must not be cached.** FastAPI stores the raw schema before the post-processor runs. The planned wrapper
  checks `app.openapi_schema is None`, so after one failure it serves the incomplete schema with `200`. It also misses
  routes added after the first build. The wrapper must call FastAPI's builder every time and remember which dict it completed.
- **Every guard must be mapped.** `require_parent` (`CHILD_FORBIDDEN`) is missing from the plan's table. It is hidden today
  because its three routes list the code by hand. A test must fail for any callable of `src/api/deps.py` used by a route
  that is neither mapped nor listed as neutral (session, state, request context, queue, service providers).
- **Service codes are checked by the e2e suite, not by a manual grep.** The shared e2e client compares each error response
  with the schema of the matched operation. In the review, all 282 distinct errors recorded this way were documented.
- **`INTERNAL_ERROR` (500) is not listed per route.** It can occur anywhere and carries no contract. It is the only code
  absent from the generated schema, an exception to the "every code appears in OpenAPI" rule of the API spec.
- **Runtime effect:** none in production, where docs are disabled. Elsewhere the schema is built once per process.
- **Framework coupling:** `iter_route_contexts` and `Dependant` move from test code into `src/`. A FastAPI upgrade must
  pass the schema tests.

**Rejected alternatives**

| Alternative | Reason |
|:---|:---|
| List every code by hand on each route | 57 of 60 operations gain at least one code from the generator, so the lists have already drifted |
| Default `responses=` on the routers | routes under one router have different guards, so codes would be over-reported |
| Let super_admin call the trainer route | needs a bypass in `require_role` and a tenant that an admin token does not have |

**Security checklist (delta)**

- [x] AuthN and AuthZ: `require_admin`; impersonation refused (A-1)
- [x] Input validation: UUID path parameter only (A-1)
- [x] Rate limit: per principal, in `get_principal` (A-1)
- [x] The schema exposes code names only, and is not served in production (A-2)

**Plan deltas (for `writing-plans-plan-epic01-remaining.md`)**

1. Task 2 test: read `former.id`, `player.id`, `trainer.id`, `coach.id` and `admin.email` into variables before the first
   request. As written it fails with `MissingGreenlet`: a `404` rolls the shared session back and expires the objects.
2. Task 2: add a test that a suspended coach's week is `200`.
3. Task 4: add `require_parent: (ErrorCode.CHILD_FORBIDDEN,)`; replace `install_openapi` as described in A-2; drop `_REF_PREFIX`.
4. Task 4: add tests for guard coverage, for a failed build that fails again on the next call, and for a late route.
5. Task 4, step 5: replace the grep with the check in the e2e client.
6. Task 4: `GET` availability routes in `me/availability.py` share `_ERRORS` with `PUT` and wrongly list
   `OVERLAPPING_WINDOWS`. Split the constant.
7. Task 6: the admin route also documents `422`, `429` and `503`; record the `INTERNAL_ERROR` exception. D5: 60 operations, not 71 routes.

**Open item**

- Resolved (01.10#1): every refused caller of trainer coach availability gets `404`.

### [TASK-001] Last three Epic-01 criteria: 01.04#1, 01.06#4, 01.07#6 (2026-12-30)

**Status:** implemented. **Sources:** decisions `B1..B6` in
`tasks/TASK-001/writing-plans-plan-epic01-last3.md` (not repeated here). B1, B4, B5 and B6 are accepted, B2 and B3 are changed by
L-2. Where the two differ, this section wins; "Plan deltas" lists the edits.

No new module, route, migration or dependency.

#### L-1. Existing trainer link (01.04#1, B1 accepted)

- The parent's own link is a condition for **creating or restoring** a child's link, not for reading back an active one.
- **Lock order is unchanged:** parent user -> player profile -> trainer (`FOR SHARE`) -> link. The parent-link check moves behind
  the locks and reads without locking.
- An inactive trainer, a trainer the parent is not linked to and another parent's child all stay the same `404`, so the
  route still does not reveal which trainers exist. The parent already sees the active link in `GET /me/players/{id}`.

#### L-2. Blocked redemption: every attempt enqueues, ARQ limits the mail (01.06#4, changes B2 and B3)

- **Accepted:** the `SHARE_BLOCKED_NOTICE_PER_CHILD` limiter goes (replaces P4-D7). Every attempt on an existing link enqueues with
  the payload and key of the epic's job table: `player_profile_id` and `share_link_id`.
- **Problem in the plan:** the worker runs with `keep_result = 0`, so ARQ forgets the job id when the job ends. With an idle
  worker nearly every attempt becomes a mail: 10 per minute per IP (`REGISTER_PER_IP`), about 14 400 per day, sent to the
  parent by a child. That also harms the sender's mail reputation.
- **Decision:** register this one job as `func(notify_parent_share_link_blocked, keep_result=3600)`. ARQ then refuses the same id
  while the job is queued, running, or finished less than one hour ago. The bound is about one mail per hour for each pair of
  child and link; other links still notify at once.
- **The global `keep_result = 0` stays** (ADR-0001). The kept entry holds two UUIDs and the job result, no secret. The result is
  empty on success. If the job raises, ARQ keeps the serialized exception for the same hour, including its message.
- **Sender contract:** an `EmailSender` must report delivery failures only as `EmailDeliveryError`, without the recipient address
  in the message. That error is retried, then logged and swallowed. Any other exception is stored as is. The console sender meets
  this today; check it before a real provider is added.
- **Accepted loss:** a notice that fails for good also blocks its pair for up to one hour. The notice is best effort.
- **Link state (B4):** any existing link notifies, as the mail points to the signed-in players page, not to the link. The child's
  response is the same for known and unknown codes.
- **Signature change (B6):** during a rollout, old and new API and worker versions cannot run each other's job. Such a notice fails
  once and is lost. This is acceptable without a shim or a queue drain; deploy the worker and the API together.

| Rejected alternative | Reason |
|:---|:---|
| Limiter in the service with a shorter window | skips the enqueue, which is what 01.06#4 was marked partial for |
| No bound (plan as written) | mail flooding, see above |
| "Notified at" column | a migration and a write for a best-effort mail |

#### L-3. `X-Impersonated-By` on every response (01.07#6, accepted)

- The audit middleware puts the admin id on `request.state` before it writes the audit row. `_render` adds the header to every
  error body, as it does for `X-Request-Id`. This covers the `500`, which Starlette builds outside all user middleware.
- The value comes only from a token whose signature was verified (expired ones included), never from request input.
- The middleware still sets the header on responses that do not pass through `_render`.
- The constant lives in `src/api/middleware.py`, because `impersonation.py` imports `errors.py`.

**Security checklist (delta)**

- [x] Authorization: no path creates or restores a link without the parent's own link (L-1)
- [x] Abuse: mail to the parent is bounded per child and link (L-2)
- [x] No personal data in Redis job payloads; kept results hold none while senders follow the sender contract (L-2)
- [x] The header is not taken from unverified input (L-3)

**Scalability:** no new query on a hot path. L-2 adds one lookup by the unique `share_links.code`, and one Redis key per pair for an hour.

**Plan deltas (for `writing-plans-plan-epic01-last3.md`)**

1. Task 2, step 4: also change `src/jobs/worker.py`. Import `func` from `arq` and `Function` from `arq.worker`, wrap the job as in L-2
   with a named constant, and widen the type of `functions` to include `Function`.
2. Task 2: `tests/unit/test_worker_settings.py` reads `function.__name__`, which `Function` does not have (it has `name`). Adapt it, and
   assert that this job keeps its result for the window while the class default stays 0.
3. Task 2, step 1c: `ck_share_links_kind_shape` does reject an expiry on a `player_static` link. Build the expired case with
   `kind=ShareLinkKind.COACH_UNIQUE` from the start.
4. Task 2, step 5: the README row and the `CHILD_CANNOT_REDEEM` row must state the one-hour merge, not only "while still queued".
5. Task 1: update the `AddTrainerLinkRequest` comment in `api-designer-spec.md`: the caller's own link is needed only for a new or
   restored link.
6. Final count: baseline + 3 still holds if delta 2 extends the existing test; + 4 with a separate one.

**Open item**

- **CONFIRM (product owner):** one hour as the merge window (L-2). It is one constant.

### [TASK-001] Deactivated trainer hidden from players: 01.12#3 (2026-12-30)

**Status:** implemented. **Source:** `tasks/TASK-001/writing-plans-plan-epic01-012-3.md` (not repeated here). The plan
is accepted except for H-1. Where the two differ, this section wins; "Plan deltas" lists the edits.

No new module, route, migration, index or dependency.

#### H-1. Pending approvals (plan Task 1, changed)

- **Accepted:** the filter is an `EXISTS` on an active trainer inside `ApprovalRepository.list_for_parent`. It writes nothing, so
  reactivation restores the row, and keyset pages stay full. Only the `pending` list and the
  `notify_parent_approval_request` job change: the job mails only for a request that this list shows.
- **Changed: a row with `charge_unconfirmed_at` stays visible.** Money may have been taken, and such a row never expires (P4-D2). If
  it is hidden, the parent cannot find the id needed to settle it. The condition is: pending, and either unconfirmed, or not
  overdue with an active trainer.
- **The visible row can be settled.** For an inactive trainer, approve on a marked row makes no new charge: it only asks the gateway
  what happened to the earlier one. Deny works as before. The response holds `trainer_id` but no trainer name or branding.
- **Listing is not authorization.** Approve and deny keep their own checks under lock. An unmarked row of an inactive trainer gives
  `409 INVALID_STATE_TRANSITION` on approve, so a client with an old list cannot start a charge.
- **Expiry continues while the trainer is inactive.** A trainer reactivated after `expires_at` does not bring the request back as
  `pending`; it is listed under `expired`, and the child asks again.

#### H-2. Public branding cache (plan Task 2, accepted; replaces the deactivation part of P4-D10)

- `AdminService` gets `forget_public` as a callable, as `ErasureService` does, so it does not depend on `BrandingService`.
- The delete runs after the commit and is best effort: a Redis failure is logged and the status change stands.
- **Bounds after a deactivation:** the service itself answers `404` at once. Browsers and proxies may reuse an earlier answer for
  5 min (`Cache-Control: max-age=300`), which no server-side delete can shorten. If the Redis delete fails, or a read in flight
  writes the old answer back, the bound is 10 min in total.
- Accepted because the data is public and holds only name, logo and colours.

| Rejected alternative | Reason |
|:---|:---|
| Hide marked rows too (plan as written) | a possible charge that nobody can see or settle, with no expiry |
| Change the status of pending rows on deactivation | loses the state that reactivation must restore; needs parent locks for a whole tenant |
| Filter in the service after the query | short pages, and a cursor over rows that the caller cannot see |
| Generation guard for the branding cache | extra Redis calls on a public read to close a 5 min window on public data |
| Read the trainer status on every public read | a database query per request, which the cache exists to avoid |

**Security checklist (delta)**

- [x] Authorization unchanged: the list stays scoped to the parent, decisions are checked under lock (H-1)
- [x] No possible charge is hidden from the person who pays (H-1)
- [x] Deactivation stays audited; no new audit action

**Scalability:** one primary key lookup on `users` per candidate row of one parent and one per notice job (H-1); one Redis `DEL` per trainer status change (H-2).

**Plan deltas (for `writing-plans-plan-epic01-012-3.md`)**

1. Task 1, step 3: use this condition, and remove the limit that says marked rows are hidden:

   ```python
   # An unconfirmed charge never expires, so its parent must always see it.
   condition = and_(
       pending,
       or_(unconfirmed, and_(PurchaseApproval.expires_at > now, trainer_is_active)),
   )
   ```

2. Task 1: add an integration test in `tests/integration/test_approval_service.py`. Set `purchases.error_after_call`, approve once to
   mark a row, add a second unmarked request, and set the trainer inactive. Only the marked row is listed; a retry of approve
   closes it as approved with one gateway call. In a throwaway copy this test passes with delta 1 and fails with the plan's condition.
3. Task 3: the approvals sentence in `api-designer-spec.md` must name the exception for unconfirmed charges. The branding sentence must
   state both bounds from H-2.
4. Task 3: the expected count becomes 1515.

**Open items**

- **CONFIRM (product owner):** a request with an unconfirmed charge stays visible for a deactivated trainer (H-1).
- **Closed:** `notify_parent_approval_request` follows the H-1 rule. For an inactive trainer it mails only for a request with an
  unconfirmed charge, so no mail points to a hidden request.

### [TASK-001] Impersonation audit gaps: 01.07#5, 01.07#6

**Status:** implemented. Plan: `tasks/TASK-001/writing-plans-plan-epic01-07-audit.md`.

- **M-1. One header parser:** the audit middleware uses `get_authorization_scheme_param`, as `HTTPBearer` does. A second
  parser that is stricter than the authenticating one lets a request run without an audit row.
- **M-2. Refresh is audited in the service:** `POST /auth/refresh` has no access token, so the middleware cannot see it.
  The row is written in the rotation transaction (no row, no new tokens). The failure is a `500`, not `503 AUDIT_UNAVAILABLE`.

### [TASK-001] Last gaps: 01.07#4, 01.08#2, 01.13#7

**Status:** implemented. Plan: `tasks/TASK-001/writing-plans-plan-epic01-010708-113.md`.

- **Hidden routes:** `IMPERSONATION_FORBIDDEN` and `IMPERSONATION_EXPIRED` keep their own answer (`DISCLOSED_CODES`).
- **Coach invites:** matched by `share_links.target_email` CITEXT equality, the identity rule of `users.email`.
- **Erasure concurrency:** erasures run one at a time (transaction advisory lock, taken before any row lock).
- **Erasure limits:** addresses replaced before migration 0011 are recovered only from redeemed coach invites (DPO
  decision needed if such data exists); `user_email_history` is new personal data (inform the DPO); other free text is
  not scanned; an email change to an erased address requested during the erasure can survive until the token purge;
  a status change or impersonation reason that quotes an erased address and is saved during the erasure keeps it, as
  does one typed afterwards;
  an address that another user replaced earlier stays in that user's `user_email_history`; in a reason, an address
  followed directly by a dot or a hyphen and a letter or digit (`<address>.Duplicate`, `<address>-dup`) reads as a
  longer domain and is not redacted.
