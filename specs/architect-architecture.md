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
