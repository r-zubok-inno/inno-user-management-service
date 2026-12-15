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
- **Accepted gap (access-token revocation):** access JWTs are stateless and `get_principal` does not check the refresh `family_id`. After logout, password change/reset or reuse detection the already issued access token stays valid until it expires (`access_ttl_seconds`, 15 min). Status, role and tenant-link changes are not affected: they are re-read per request with the 30 s cache bound above. If this gap becomes unacceptable, add a Redis "revoked family" set with TTL = access TTL and check it in `get_principal`.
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
- **Invariant:** `require_role` has no super_admin bypass, and none may be added. If a bypass were added, a direct admin
  action would act on a parent's dependents without an impersonation audit row.
- **Tests:** one e2e `403` per route for a direct super_admin token, and one success through an impersonated token, which
  asserts that the audit row exists.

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

- [x] AuthZ: no super_admin bypass in `require_role` (R-01). Admin parent actions are always inside an audited impersonation.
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
