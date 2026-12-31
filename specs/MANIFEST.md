# Project: inno-user-management-service

Identity, authentication, RBAC and trainer-tenancy service (Epic-01). It issues JWT/refresh tokens and owns the user/profile graph, ShareLink onboarding, availability, admin impersonation and GDPR erasure. Epics 02-08 use its `deps.py` for caller identity and tenant scope.

## Specs Index

| File | Purpose | Depends On | Last Updated |
|------|---------|------------|--------------|
| architect-architecture.md | System design, components, data flow | - | 2026-12-28 (TASK-001, Epic-01 audit gap fixes G-1..G-6, load results; NFR-001/004 not met; admin coach availability and OpenAPI error codes A-1, A-2, implemented; 2026-12-29 S3 and local commerce adapters; 2026-12-30 final Epic-01 criteria; last three criteria L-1..L-3, implemented; deactivated trainer H-1, H-2, implemented; 2026-12-31 last gaps 01.07#4, 01.08#2, 01.13#7, `user_email_history`, migration 0011) |
| api-designer-spec.md | Endpoints, schemas, authentication | architect-architecture | 2026-12-28 (TASK-001, P4 contract, logo limits, SVG rules; gap fixes, register locking; admin coach availability, generated error codes and examples; 2026-12-29 Epic-01 partial criteria: events, RSVP, payment methods, `PUT /me/avatar`; 2026-12-30 `GET /content`, child erasure, 403/404 rules; deactivated trainer: pending approvals list and branding cache, 01.12#3) |
| docs-generator-implementation.md | Build process, deployment, tooling | - | - |

## Key Decisions

- Layered, layer-first `src/` (api -> services -> repositories -> models); services own transactions
- Tenant = JWT `trainer_id` claim, also stored on the refresh row; switch-context rotates the pair; link validity is checked per request (30 s cache); user status is read from Postgres per request
- One-time tokens in Postgres `one_time_tokens`, consumed with an atomic conditional UPDATE; issuing a new one supersedes the previous one
- Append-only `audit_log` (no FKs, INSERT/SELECT grant only); impersonation audit is fail-closed
- Jobs: ARQ behind the `JobQueue` Protocol, enqueued after commit with a deterministic job_id; outbox is the upgrade path
- Refresh grace (5 s): encrypted successor kept on the consumed row in Postgres (not Redis)
- Access JWT carries `fid` (refresh family id); principal cache is one Redis hash per user; email jobs get only the one-time-token row id, the raw token is AES-GCM encrypted on the row until sent (decision A2)
- P3/P4 rules (TASK-002): no super_admin bypass in `require_role`; trainer erasure needs an empty tenant (`TENANT_NOT_EMPTY`, trainer row `FOR UPDATE` vs `FOR SHARE` on occupancy-creating paths); approval expiry is by time with a committed lazy flip, and the sweeper only cleans up; impersonation target must be `active` (`TARGET_NOT_ACTIVE`); trainer ends player links through `DELETE /trainer/players/{player_id}` (OI-02.1)
- P3 admin rules (TASK-003): lifecycle checks are 404 -> 403 -> 409; pending users are stopped by erasure, not deactivation; trainer deactivation invalidates the cache of active tenant users by id in batched pipelines, best-effort after commit (30 s TTL is the bound); admin free-text reasons never go into append-only `audit_log` (`user_status_changes.reason`, scrubbed on erasure); `user_erasures` is purged nightly at `legal_retention_until`, except rows whose objects are not purged (G-1)
- Impersonation (TASK-003): session row keyed by the refresh family id, checked on every `act` request; fail-closed audit middleware; erasure is in-place anonymisation with a retention ledger purged nightly
- API: `/api/v1`, tenant only via JWT claim, refresh token in JSON body, one error envelope with `error_code` catalogue; `switch-context` returns a token pair; `POST /admin/users/{id}/resend-invite` closes the lost-job gap
- P2 rules (TASK-001, `P2-D1..D25` in `tasks/TASK-001/writing-plans-plan-p2.md`): availability and coach assignment (D1-D3); deferred to P4: `Idempotency-Key`, parent notification (D4, D8; P4 delivered the key on approve/deny only, not on `POST /me/players`); object store and RSVP are stubs (D5, D6); profile schema and tenant validity (D9-D11); child login in P2 (D7); registration and redemption (D12-D19); email change is refused under impersonation and for child logins, 3/hour, revokes sessions (D20-D23); avatar validation (D24, D25)
- P4 rules (TASK-001, `P4-D1..D10` in `tasks/TASK-001/writing-plans-plan-p4.md`): child purchases need parent approval, expiring after 48 h; an unknown charge outcome blocks expiry until settled; only validated logo bytes are published; camp conversion is a port and stub only
- Avatar objects of erased users are purged by the prefix `avatars/{user_id}/`, not by the stored key (OI-03.1)
- Epic-01 gap fixes (TASK-001, G-1..G-6 in `architect-architecture.md`; implemented): object purge tracked by `user_erasures.objects_purged_at`; audit of expired impersonation tokens (unbounded since 2026-12-30); token purge with `SKIP LOCKED`; verified parent required for every approve; a signup locks the static share link last
- Remaining gaps (TASK-001, A-1/A-2 in `architect-architecture.md`; implemented): super_admin reads a coach's week through its own `/admin` route; guard error codes in OpenAPI are derived from the dependency tree, service codes stay on the route
- Last three criteria (TASK-001, L-1..L-3 in `architect-architecture.md`; implemented): the parent's own trainer link is needed only to create or restore a child's link; every blocked child redemption enqueues a notice and ARQ merges repeats per child and link for one hour (replaces P4-D7); `X-Impersonated-By` is added where errors are rendered, so 500 and 503 carry it
- Deactivated trainer (TASK-001, H-1/H-2 in `architect-architecture.md`; implemented): `GET /me/approvals` hides pending requests of an inactive trainer, except those with an unconfirmed charge; deactivate and reactivate delete the public branding cache key (changes P4-D10)
- Impersonation audit gaps (TASK-001, M-1/M-2 in `architect-architecture.md`; implemented): the audit middleware and `HTTPBearer` share one header parser; a refresh of an impersonation session is audited in the rotation transaction
- Last gaps (TASK-001; implemented): hidden routes keep `401 IMPERSONATION_EXPIRED`; coach invites match by CITEXT; replaced emails are kept in `user_email_history` and erasure removes every known address (limits: `architect-architecture.md`)

## Tech Stack

Python >= 3.14, uv, FastAPI, SQLAlchemy 2 async + asyncpg, Alembic, PostgreSQL 16, Redis 7, ARQ, argon2-cffi, PyJWT, zxcvbn, cryptography (AES-GCM/HKDF), structlog, OpenTelemetry, pytest + testcontainers

---

*This manifest is updated automatically by architect, api-designer, and docs-generator skills.*
*See `../spec-desc.md` for specification structure guidelines.*
