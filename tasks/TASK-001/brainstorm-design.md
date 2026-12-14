# Epic-01 — User Management & Authentication: Design

> Superseded where it conflicts with specs/architect-architecture.md (ADR changes: switch-context token pair, grace entry in Postgres).

> Requirements: [requirements-analyst-requirements.md](requirements-analyst-requirements.md) (FR/NFR/BR/G-ids referenced below).
> Conventions: `python-accelerator/Task/Epics/00_Backend_Conventions.md` (Conv §N). This design records **deltas and decisions** only and does not restate them.

## Problem Statement

Epics 02–08 depend on knowing who the caller is, which trainer (tenant) they act under, and what they may touch.
The source spec defines this well but leaves 17 gaps (G-01…G-17): missing endpoints, schema statements
that cannot be implemented as written, and decisions it never made. This design closes them so that
`/writing-plans` can produce phases P0–P4 without coming back with questions.

## Proposed Solution

This is a layered FastAPI service under `src/` (Python ≥ 3.14, uv). The decisions below were taken in the brainstorm:

| # | Decision | Closes |
|:---|:---|:---|
| D-01 | Tenant context comes only from the JWT `trainer_id`. Players and coaches switch context with `POST /auth/switch-context`, which re-issues the token pair (see ADR change in `specs/architect-architecture.md`) after checking for an active link | G-01 |
| D-02 | One-time tokens (reset, verify, setup, email-change) live in a Postgres `one_time_tokens` table and are consumed with an atomic conditional UPDATE | G-03, G-07 |
| D-03 | This epic creates a minimal `audit_log` table written through `AuditService`. Ownership moves to Epic-07 later | G-17 |
| D-04 | Refresh tokens travel in the JSON body, not in cookies | G-14 |
| D-05 | Password policy: at least 12 characters and `zxcvbn` (PyPI `zxcvbn` ≥ 4.5) score ≥ 3. No breach check | G-13 |
| D-06 | Jobs run on ARQ behind a `JobQueue` Protocol. ARQ is maintenance-only (#510), and the Protocol keeps a later swap to another queue limited to the adapter and worker | — |
| D-07 | Child login takes an optional real email. Without one, the child gets the synthetic email `child+<uuid>@users.invalid` and logs in with a `username` | G-04 |
| D-08 | Trainer organisation management covers **coaches only**. Player CRM belongs to Epic-03 | G-02, G-08 |
| D-09 | 5 s grace window on refresh reuse. A retry of a request whose successor was just issued returns that same successor | — (addition beyond the spec) |
| D-10 | `PUT /me/availability` stays (it replaces a full collection idempotently). The avatar and logo uploads become `POST …/upload-url` + `POST …/confirm` | G-12 |
| D-11 | `X-Impersonated-By: <admin_uuid>` is kept as the spec defines it. The admin UUID is not PII | G-15 |
| D-12 | User status is read on every request, with an optional 30 s Redis cache that is invalidated whenever status changes | FR-010 |

## Architecture

```
src/
  api/deps.py            # current_principal, require_role, require_tenant_scope, SuperAdminScope,
                         # password-change gate, cursor pagination, Idempotency-Key
  api/middleware.py      # request id; impersonation audit + X-Impersonated-By; rate-limit hook
  api/v1/{auth,me,players,approvals,trainer,public,admin}/{routes,schemas}.py
  services/              # Auth, Token, Profile, Registration, ShareLink, Player, Coach, Availability,
                         # Approval, AdminUser, Impersonation, Branding, Audit
  repositories/          # tenant-scoped repos take trainer_id as a required argument; no bare get(id)
  models/identity.py, models/audit.py
  jobs/identity_jobs.py  # ARQ functions + WorkerSettings.cron_jobs
  core/{config,security,errors,clock,logging,pagination,ports}.py
  db/{base,session}.py, alembic/
```

**Ports (`core/ports.py`):** `Clock`, `EmailSender`, `ObjectStorage`, `JobQueue`, `RsvpGateway` (Epic-02),
`PaymentGateway` (Epic-05), `CampSubmissionReader` (Epic-08). Each port has a production adapter and a test fake.
Gateways for epics that do not exist yet raise `ExternalServiceError("NOT_AVAILABLE")` until those epics land.

**Request pipeline:** request-id middleware → rate limiter → `current_principal` (decode JWT with a pinned algorithm and `kid`;
load `status`/`must_change_password`; if `act` is present, check that the impersonation session is open) →
`require_role` → password-change gate (allowlist: `POST /me/password`, `POST /auth/logout`, `GET /me`) →
route → service → impersonation-audit middleware on the way out.

**Transactions:** the service owns `async with session.begin()`. Repositories never commit. `JobQueue` buffers
enqueue calls and flushes them **after commit**, so a rollback never sends a job.

**Argon2id** (`time_cost=3, memory_cost=64 MiB, parallelism=4`): hashing runs in `anyio.to_thread.run_sync` with a
bounded `CapacityLimiter`. A missing user still runs a dummy verify. Capacity planning for NFR-001 is about 5 cores and about 3.2 GB of transient memory at 50 RPS.

## Data Model

The tables in spec §7 apply, with these changes:

| Change | Detail |
|:---|:---|
| `users.username` | `citext UNIQUE NULL`. Login matches `email = :id OR username = :id` (D-07) |
| `coach_profiles` | Surrogate `id` PK; `is_active bool NOT NULL DEFAULT true`; `uq_coach_one_active_trainer (user_id) WHERE is_active` (G-11) |
| `one_time_tokens` | `id, user_id FK, purpose enum(password_reset, email_verify, trainer_setup, email_change), token_hash UNIQUE, payload JSONB NULL, expires_at, used_at NULL`. Consumed with `UPDATE … SET used_at=now() WHERE token_hash=:h AND used_at IS NULL AND expires_at>now() RETURNING *` |
| `audit_log` | `id, actor_user_id, act_user_id NULL, action, target_type, target_id, metadata JSONB, request_id, ip_hash, occurred_at`. Index `(target_type, target_id, occurred_at)` |
| `idempotency_keys` | Per Conv §5 |
| Extensions / types | `citext`, `btree_gist`, `pg_trgm`; `CREATE TYPE timerange AS RANGE (subtype = time)` (G-09) |
| Availability exclusion | `EXCLUDE USING gist (subject_type WITH =, subject_id WITH =, weekday WITH =, timerange(start_time, end_time, '[)') WITH &&)`. Half-open, so adjacent windows are allowed |
| Dependent age | No DB CHECK. `PlayerService` validates ages 1–18 through `Clock` at creation and update (G-10) |
| `player_profiles.skill_level` | `text NULL` until Q-01.01 is decided |
| Search | GIN trigram indexes on `users.email` and `profiles (first_name, last_name)` for `GET /admin/users?query=` (NFR-003) |
| Keys / FKs | UUIDv7 via stdlib `uuid.uuid7()`; every FK is `ON DELETE RESTRICT` |
| Pagination | Keyset on `(created_at, id)`; opaque base64 cursor |

## API Design

The endpoints in spec §8 apply, with these changes and additions:

| Method | Path | Role | Notes |
|:---|:---|:---|:---|
| POST | `/api/v1/auth/switch-context` | player, coach | `{trainer_id}` → new access token. No active link ⇒ `404 CONTEXT_NOT_LINKED` |
| POST | `/api/v1/auth/setup` | public | `{token, new_password}` (trainer_setup). Sets the password, verifies the email, clears `must_change_password`, returns a token pair |
| POST | `/api/v1/me/password` | any | `{current_password, new_password}`. Revokes every other refresh family |
| POST | `/api/v1/me/email-change` | any | Issues an email_change token to the new address |
| POST | `/api/v1/auth/email-change/confirm` | public | `{token}`. Swaps the email; `409 EMAIL_TAKEN` on conflict |
| POST | `/api/v1/me/avatar/upload-url` · `/me/avatar/confirm` | any | Replaces `PUT /me/avatar`. ≤ 5 MB; jpeg/png/webp |
| POST | `/api/v1/trainer/branding/logo/upload-url` · `/logo/confirm` | trainer | ≤ 2 MB; png/svg/webp; SVG sanitised on confirm |
| POST | `/api/v1/me/players/{id}/login` | player (parent) | `{email?, username, password}`. Creates the child `users` row and sets `login_user_id` |
| PUT | `/api/v1/me/players/{id}/availability` | player (parent) | Dependent's week (US-01.09) |
| GET/PATCH | `/api/v1/me/coach-profile` | coach | bio, credentials, certifications, is_public |
| GET | `/api/v1/public/coaches/{id}` | public | Only when `is_public`; otherwise `404` |
| GET | `/api/v1/trainer/coaches` | trainer | Cursor-paginated |
| GET | `/api/v1/trainer/coaches/{id}/availability` | trainer | Tenant-scoped (G-08) |
| POST | `/api/v1/trainer/coaches/{id}/deactivate` | trainer | Sets `coach_profiles.is_active=false`; audited |

**Key flows**
- **ShareLink redemption:** `SELECT … FOR UPDATE` on the `share_links` row, then validate it, insert the graph, and run `UPDATE … SET use_count=use_count+1 WHERE … AND (max_uses IS NULL OR use_count<max_uses)` → event → commit → enqueue welcome and verification jobs. The lock makes concurrent redemptions of one link run one at a time.
- **Refresh:** hash the token and `SELECT … FOR UPDATE`.
  - Expired or revoked: `401`.
  - Consumed less than 5 s ago, with a grace entry in Postgres (`refresh_tokens.grace_ciphertext`, ADR change): return that stored successor (D-09).
  - Consumed, otherwise: revoke the family, write an audit row and return `401 REFRESH_REUSE_DETECTED`.
  - Unused: stamp `consumed_at`, insert the successor, write the grace entry, return the pair.
- **Impersonation:** start = check the target is not a super_admin, insert the session, issue an access token (`sub=target, act=admin, exp≤60m`) and a refresh token. Admin routes reject any principal that carries `act`. Exit, or the expiry cron, closes the session and marks the `jti` revoked; `deps` checks the session on every `act` request.
- **Erasure:** in one transaction, lock the user, anonymise the user and profile and every owned dependent (including child login users), revoke all refresh families, insert the `user_erasures` row and write audit. A second call returns `409 ALREADY_ERASED`.

## Error Handling

- `core/errors.py` holds a `DomainError(code: ErrorCode, message, details)` hierarchy (NotFound / PermissionDenied / Conflict / RateLimited / ExternalService / Unauthorized). `ErrorCode` is a `StrEnum` that catalogues every code in spec §9 plus `PASSWORD_CHANGE_REQUIRED`, `CONTEXT_NOT_LINKED` and `TOKEN_INVALID`.
- One exception handler emits the envelope from Conv §5. Route `responses=` metadata is generated from the catalogue so every code appears in OpenAPI.
- `IntegrityError` is translated by constraint name: `uq_users_email` → `EMAIL_TAKEN`, `uq_trainer_profiles_slug` → `SLUG_TAKEN`, `uq_coach_one_active_trainer` → `COACH_ALREADY_ASSIGNED`, the exclusion constraint → `OVERLAPPING_WINDOWS` (422).
- `401` responses on token problems never reveal which check failed, except for the specified codes (`REFRESH_REUSE_DETECTED`, `IMPERSONATION_EXPIRED`).
- Jobs: ARQ retries 5 times with exponential backoff, then a structlog `job.dead_letter` record. Each job re-reads state by id and checks its idempotency guard.
- Unavailable cross-epic gateways return `502 NOT_AVAILABLE` and never fail silently.

## Testing Strategy

- **Infrastructure:** testcontainers provides Postgres 16 and Redis 7 once per session. Each test runs in a transaction that is rolled back. Concurrency tests use real commits on a truncated schema. `FrozenClock` is injected for every TTL rule.
- **Unit:** password policy, token claims, `check_conflict` at the boundaries 15:59, 16:00, 18:00 and 18:01, ShareLink validity, age calculation, error mapping, services with fake repositories.
- **Integration:** every repository; every CHECK, UNIQUE, partial and EXCLUDE constraint; rollback of trainer provisioning; refresh family revocation and the grace window; one-time token single use; Alembic upgrade and downgrade; one test per job.
- **E2E:**
  - Every acceptance criterion.
  - `PERMISSION_MATRIX`: a table-driven, parametrised test covering each ❌ cell and each child-forbidden route (`403`).
  - Isolation suite: routes tagged `tenant_scoped` are checked against `app.routes`, so a new route can't skip the suite. Calling with tenant B's ids as tenant A must return `404`.
  - Impersonation audit row and header.
  - `429` + `Retry-After`.
- **Concurrency:** 20-way `coach_unique` redemption (exactly 1 success), 200-way static redemption (0 lost writes), 10-way approve (exactly 1 effect).
- **GDPR:** scan every text and JSONB column (from `information_schema`) for the original email.
- **Load:** k6 scripts in `tests/load/` plus a seed script for 10 000 users (NFR-001…004).

## Security Considerations

- **JWT:** signed with `JWT_SIGNING_KEY` from the environment (`pydantic-settings`); `algorithms` pinned on decode; `kid` header for key rotation; access TTL 15 min.
- **Stored secrets:** refresh and one-time tokens are stored only as SHA-256 hashes and compared with `hmac.compare_digest`. Refresh tokens are 256-bit (`secrets.token_urlsafe(32)`).
- **Refresh grace entry:** the successor is encrypted with AES-GCM under a key derived (HKDF) from the consumed token. The 5 s limit is enforced at decrypt time.
- **Hashing input:** IP and user-agent are stored only as HMAC-SHA-256 with a salt from the environment.
- **Login:** constant-time failure path; no enumeration on login, reset, or registration except the specified `ACCOUNT_EXISTS`.
- **Logs:** structlog redacts `email, phone, password, token, birth_date, first_name, last_name`.
- **Uploads:** content-type allowlist, size cap, random keys, a virus-scan hook in `ObjectStorage.confirm`. SVG is parsed with `defusedxml` and passed through an element/attribute allowlist that strips `script`, `foreignObject` and `on*`.
- **Admin:** routes are closed to impersonated principals; every state-changing admin action writes to `audit_log`.
- **GDPR:** anonymisation in place, hashed email ledger, `legal_retention_until`.

## Open Questions

- Q-01.01 Skill-level values (stored as `text` until decided). Q-01.02 Age grouping (affects Epic-02 only).
- Q-01.04 Which emails are required at launch; the default is all 7 notification jobs.
- Q-01.05 Verification gating. Assumed: it gates purchases and ShareLink redemption, not login.
- Q-01.06 Coach notification on an override (Epic-02). Q-01.07 Refresh TTL; assumed 30 d.
- FR-031 camp conversion: the Epic-08 payload shape is unknown; it stays behind the `CampSubmissionReader` stub in P4.
- G-16 (resolved 2026-12-14, see requirements G-16): P0 must confirm cp314 wheels for `asyncpg`, `argon2-cffi`, `zxcvbn` (tested only to 3.13) and `arq`.
- SVG sanitiser: `defusedxml` with a custom allowlist versus a dedicated library. To be settled in the plan.
- What happens when a dependent turns 18 (conversion to an independent account) is post-MVP.
