# Epic-01 — User Management & Authentication: Requirements

## Overview

This epic is the identity and access foundation of the service. It covers authentication, the refresh-token
lifecycle, RBAC with 4 roles, trainer tenant isolation, the profile graph (trainer / coach / player /
parent→child), ShareLink invitations, availability windows, admin impersonation, and GDPR erasure.
Every downstream epic (02–08) gets the caller identity, tenant and permissions from `deps.py`
(`current_principal`, `require_role`, `require_tenant_scope`) and never computes them again.

**Scope decision (TASK-001):** the full epic, delivered in 4 phases (§Delivery Phases). Dependencies on
epics that do not exist yet (02 RSVP, 05 Payments, 07 Audit, 08 Forms) are stubbed behind Protocols.

**Project layout decision:** keep Python ≥ 3.14 and the `src/` package. The Conventions §2 tree is mapped onto
`src/` (`src/api/v1/<domain>/`, `src/services/`, `src/repositories/`, `src/models/`, `src/jobs/`,
`src/core/`, `src/db/`). This overrides the Conventions' "Python 3.12 / `app/`". Every path in the source spec
that starts with `app/` should be read as `src/`.

## Source

- `python-accelerator/Task/Epics/Epic-01_User_Management_Authentication_SPEC.md` (sections are cited as `§N`)
- `python-accelerator/Task/Epics/00_Backend_Conventions.md` (cited as `Conv §N`)

---

## Functional Requirements

### Authentication & session

1. **FR-001: Login.** `POST /api/v1/auth/login` with email and password. Argon2id verification. Returns an access JWT and an opaque refresh token.
   - Acceptance: every failure returns `401 INVALID_CREDENTIALS`. A missing user still runs a dummy hash verification, so the failure path takes constant time. `last_login_at` is stamped on success. A user with an unverified email can log in, and the response carries `email_verified: false`. A user whose status is `inactive` or `deleted` gets `401`.
   - Priority: High (P1)
2. **FR-002: Refresh rotation.** `POST /api/v1/auth/refresh`.
   - Acceptance: the presented token is read with `SELECT … FOR UPDATE`. On success the token gets `consumed_at` and a successor is created in the same `family_id`. Presenting a consumed token revokes the whole family and returns `401 REFRESH_REUSE_DETECTED`, plus an audit row. An expired or revoked token returns `401`.
   - Priority: High (P1)
3. **FR-003: Logout.** `POST /api/v1/auth/logout` revokes the refresh family. — High (P1)
4. **FR-004: Password reset.** `POST /auth/password-reset/request` (always `202`, no user enumeration) and `POST /auth/password-reset/confirm` (token TTL 1 h, single use).
   - Acceptance: a token cannot be used twice. A successful reset revokes all refresh families. The rate limit is 5/hour per email. — High (P1)
5. **FR-005: Email verification.** `POST /auth/verify-email` (token TTL 24 h) and `POST /auth/verify-email/resend` (authenticated, rate limited). — High (P1)
6. **FR-006: Forced password change.** Trainers provisioned by an admin have `must_change_password=true`. Until they change it, every endpoint except the change-password and setup endpoints returns `403 PASSWORD_CHANGE_REQUIRED`. *(The endpoint is missing from the spec. See Gap G-03.)* — High (P1)
7. **FR-007: Rate limiting** (Conv §4). Redis fixed window. Limits: login 10/min per IP **and** 5/min per email; password reset 5/hour per email; all other routes 300/min per principal. Exceeding a limit returns `429` with `Retry-After`. — High (P1)

### Authorization & tenancy

8. **FR-010: Principal dependency.** `current_principal` returns `(user_id, role, trainer_id, act)`. The user's status is read again on every request, so a deactivated user's tokens stop working on the next call. — High (P1)
9. **FR-011: `require_role(*roles)`** dependency. A role not in the list gets `403`. — High (P1)
10. **FR-012: Tenant scope.** `require_tenant_scope` takes `trainer_id` from the token only. `SuperAdminScope` is an explicit marker on each endpoint. A cross-tenant read returns `404`, never `403`. — High (P1)
11. **FR-013: Permission matrix (§6).** Enforced in the service layer. Every ❌ cell has a test that asserts `403`. Every "own tenant" cell has a test that asserts `404`. — High (P1)
12. **FR-014: Trainer context switching.** A player linked to several trainers sees one isolated context per trainer. `GET /me/contexts` lists the contexts. There is no aggregated view across trainers. *(The mechanism that changes the token's `trainer_id` is unspecified. See G-01.)* — High (P2)

### Super Admin user management

13. **FR-020 (US-01.01): Provision a trainer.** `POST /admin/users/trainers`.
    - Acceptance: returns `201 {id, email, business_name, slug, status:"pending"}` and never a password. `users`, `profiles` and `trainer_profiles` are created in one transaction. A random 32-byte password is set together with `must_change_password=true`. The `send_trainer_invite` job is enqueued with a setup token (24 h TTL, single use). A duplicate email returns `409 EMAIL_TAKEN`, a duplicate slug returns `409 SLUG_TAKEN`; both come from translating `IntegrityError`, not from a pre-check. A non-admin caller gets `403`. An audit row `trainer.created` is written. — High (P3)
14. **FR-021: User directory.** `GET /admin/users` with a cursor. Filters: role, status, trainer, query. `limit` defaults to 50 (max 200). — High (P3)
15. **FR-022: Read and edit any user.** `GET/PATCH /admin/users/{id}`. — Medium (P3)
16. **FR-023 (US-01.12): Deactivate and reactivate.**
    - Acceptance: deactivation sets `status=inactive`, revokes all refresh families and leaves historical rows untouched. Deactivating a trainer hides that tenant from players. Reactivating a `deleted` user returns `409 USER_ERASED`. Both transitions write an audit row. — High (P3)
17. **FR-024 (US-01.13): GDPR erasure.** `DELETE /admin/users/{id}`.
    - Acceptance: data is anonymised in place: `email='erased+<uuid>@invalid'`, `password_hash` is randomised, names become "Deleted User" / "Deleted Player", and phone, school and avatar are set to null. The user gets `status=deleted` and `deleted_at`, and all refresh families are revoked. Foreign keys are never cascaded. A `user_erasures` row stores the hashed email and `legal_retention_until`. The parent's dependents are erased in the same transaction. A second `DELETE` returns `409 ALREADY_ERASED`. A test asserts that no plaintext copy of the email survives in any table or index. — High (P3)
18. **FR-025 (US-01.07): Impersonation.** `POST /admin/users/{id}/impersonate` and `POST /auth/impersonation/exit`.
    - Acceptance: returns `200` with a token pair where `sub=target`, `act=admin` and TTL ≤ 60 min. Targeting a super_admin returns `403 CANNOT_IMPERSONATE_ADMIN`. An `impersonation_sessions` row is created. Calling exit closes the session and revokes the `jti`. An expired session returns `401 IMPERSONATION_EXPIRED`. Every request that carries `act` writes an audit row (method, path, target) and gets the response header `X-Impersonated-By`. An impersonated principal calling `/admin/*` gets `403`. — High (P3)

### Player / parent

19. **FR-030 (US-01.02): Register via ShareLink.** `POST /auth/register?share_code=`.
    - Acceptance: an unknown, inactive, expired or exhausted code returns `404 SHARE_LINK_INVALID`; the four cases share one code so the response is not an oracle. A new email creates user, profile, player_profile and link, and returns `201` with a token pair. An already authenticated user returns `200` and gets only the missing link. An existing email sent unauthenticated returns `409 ACCOUNT_EXISTS` with `details.action="login_then_redeem"`. A parent passes `player_profile_ids[]`; an empty list returns `422` and a profile they do not own returns `404`. A `coach_unique` link used by a non-coach returns `409 WRONG_LINK_KIND`. `use_count` is incremented atomically. The `share_link_events(registered)` row is written, and `send_welcome_email` and `send_verification_email` are enqueued. Concurrency: 20 parallel redemptions of one `coach_unique` link produce exactly 1 success; 200 concurrent redemptions of one static link lose 0 writes. Redeeming requires a verified email (Q-01.05 assumption) for authenticated callers. — High (P2)
20. **FR-031: Registration from a camp submission.** `POST /auth/register?camp_submission_id=` pre-fills data from an Epic-08 submission. *(No acceptance criteria. See G-06.)* — Low (P4, Epic-08 stub)
21. **FR-032 (US-01.03): Create a dependent.** `POST /me/players`.
    - Acceptance: `display_name`, `birth_date` and `gender` are required. An age outside 1–18 returns `422 INVALID_AGE`. Each id in `trainer_ids[]` must already be linked to the caller, otherwise `404`. The same name and birth date under the same owner returns `409 DUPLICATE_PLAYER` unless `?allow_duplicate=true`. Returns `201` with the profile and its links. The parent's own player profile is created implicitly at registration. — High (P2)
22. **FR-033: Dependent CRUD.** `GET/PATCH/DELETE /me/players/{id}`. A profile the caller does not own returns `404`. PATCH can toggle `token_spend_requires_approval`. — High (P2)
23. **FR-034 (US-01.04): Child↔trainer links.** POST to add: `201`, or `200` if the link already exists. DELETE to remove: sets `status=inactive`, never a hard delete. A future paid RSVP blocks removal with `409 ACTIVE_COMMITMENTS` (the RSVP check comes from an Epic-02 Protocol stub). — Medium (P2)
24. **FR-035 (US-01.05): Purchase approvals for children.** `GET /me/approvals` and `POST /me/approvals/{id}/approve|deny`.
    - Acceptance: a purchase by a child creates a `pending` row and returns `202`; nothing is charged. USD purchases always need approval. Token spend needs approval when the per-child flag is set. Approve calls the owning service (an Epic-02/05 Protocol) inside the same transaction. Deny stores `parent_note` and enqueues `notify_child_decision`. A row that is no longer pending returns `409 APPROVAL_NOT_PENDING`. Another parent's row returns `404`. Expiry happens at 48 h through a job. `Idempotency-Key` is required. 10 parallel approve calls produce exactly 1 effect. — Medium (P4)
25. **FR-036 (US-01.06): Child login.** Credentials live on a separate `users` row referenced by `login_user_id`. A child token may only carry the trainers linked to that profile. A child redeeming a ShareLink gets `403 CHILD_CANNOT_REDEEM` and `notify_parent_share_link_blocked` is enqueued. Children may not create dependents, manage payment methods or complete purchases; each such endpoint has a `403` test. *(The endpoint that provisions the child's login is missing. See G-04.)* — Medium (P4)
26. **FR-037 (US-01.09): Player availability.** `GET/PUT /me/availability` replaces the full week (delete and insert in one transaction). Overlapping windows return `422 OVERLAPPING_WINDOWS`, which a GiST constraint also enforces. `start ≥ end` returns `422`. Times are stored as local wall-clock time plus the profile timezone. A parent can set a dependent's week with `PUT /me/players/{id}/availability`. Only linked trainers can read it. — High (P2)

### Coach

27. **FR-040 (US-01.08): Coach invite.** `POST /trainer/share-links {kind:"coach_unique", target_email}` returns `201 {code, kind, expires_at=+7d, max_uses:1}`. An email mismatch returns `403 LINK_EMAIL_MISMATCH`. A coach who is already active elsewhere gets `409 COACH_ALREADY_ASSIGNED`. The `coach_profiles` row is created and the link is exhausted in one transaction. `trainer_id` comes from the token. — High (P2)
28. **FR-041 (US-01.10): Coach "My Times".** Same contract as FR-037 with `subject_type=coach`. Only the coach's trainer and super_admin can read it; anyone else gets `404`. — High (P2)
29. **FR-042: `AvailabilityService.check_conflict(subject, start, end)`.** A pure function used by Epic-02. Unit-tested at the minute boundaries 15:59, 16:00, 18:00 and 18:01 against a 16:00–18:00 window. — High (P2)
30. **FR-043: Coach public profile.** Fields: bio, credentials, certifications, `is_public`. *(No endpoint is listed. See G-05.)* — Low (P2)

### Trainer

31. **FR-050: ShareLink management.** `GET/POST /trainer/share-links` and `DELETE /trainer/share-links/{id}` (deactivates). Kinds: `player_static` (unlimited, no expiry) and `coach_unique`. — High (P2)
32. **FR-051: Public ShareLink preview.** `GET /public/share-links/{code}` returns trainer name, kind and validity, and records `share_link_events(opened)`. — Medium (P2)
33. **FR-052: Read player availability.** `GET /trainer/players/{id}/availability`, tenant-scoped. — High (P2)
34. **FR-053 (US-01.14): Branding.** `GET/PATCH /trainer/branding`. Colours must match `^#[0-9A-Fa-f]{6}$`. The logo uses a two-phase presigned upload (≤ 2 MB, png/svg/webp), and SVG is sanitised on write. `GET /public/trainers/{slug}/branding` is unauthenticated, cached for 5 min, and returns only logo URL, colours and business name. — Medium (P4)
35. **FR-054: Manage the trainer's own organisation's users.** *(No endpoints exist in §8. See G-02.)* — Medium (P2)

### Own profile

36. **FR-060 (US-01.11): Profile.** `GET/PATCH /me`. Editable fields: names, phone, school, timezone. Role, status and email cannot be patched. Unknown fields return `422` (`extra="forbid"`). — High (P1)
37. **FR-061: Avatar.** `POST /me/avatar/upload-url` returns a presigned URL and `avatar_key`. `POST /me/avatar/confirm` validates the object (≤ 5 MB, jpeg/png/webp) before saving the key. — Medium (P2)
38. **FR-062: Email change.** `POST /me/email-change` starts re-verification. The old email stays active until the new one is confirmed. — Medium (P2)

---

## Non-Functional Requirements

1. **NFR-001: Login latency.** Metric: p95 of `POST /auth/login` < 300 ms at 50 RPS (k6).
2. **NFR-002: Profile reads.** Metric: p95 of `GET /me` < 100 ms. p95 of other authenticated profile GETs < 200 ms.
3. **NFR-003: Admin directory.** Metric: p95 of `GET /admin/users?limit=50` over 10 000 users < 500 ms, and `EXPLAIN ANALYZE` shows an index scan.
4. **NFR-004: Registration.** Metric: p95 of `POST /auth/register` < 400 ms with 100 concurrent requests. 200 concurrent requests on a static link lose 0 writes.
5. **NFR-005: Argon2id cost.** `time_cost=3, memory_cost=64 MiB, parallelism=4`. Metric: one verification takes ≥ 100 ms on target hardware (benchmarked). Note the tension with NFR-001: with 4-way parallelism and 64 MiB per hash, 50 RPS needs about 5+ CPU cores and about 3.2 GB of transient memory. Size the workers accordingly and run hashing in a threadpool (`run_in_threadpool`) so it does not block the event loop.
6. **NFR-006: Tenant isolation.** Metric: 0 cross-tenant reads in the isolation suite. This is a hard gate.
7. **NFR-007: Impersonation audit.** Metric: 100 % of requests that carry `act` have an audit row.
8. **NFR-008: Quality gates.** Coverage ≥ 85 % on `src/services/` and `src/api/`. ruff and mypy (strict, `disallow_untyped_defs`) pass with no errors. `pip-audit` passes. Alembic upgrade and downgrade are tested.
9. **NFR-009: Observability.** structlog JSON logs with a correlation id per request. A processor redacts PII by key (email, phone, DOB). OpenTelemetry traces.
10. **NFR-010: Load scripts.** Every target above has a script in `tests/load/`.

## Business Rules

1. **BR-001:** Login never reveals whether an email exists, and the failure path takes constant time (dummy hash).
2. **BR-002:** Password policy: at least 12 characters and a `zxcvbn` score ≥ 3. *(The spec calls this a "breached-password list" check, but zxcvbn measures strength and does not check breaches. See G-13.)*
3. **BR-003:** Access JWT TTL is 15 min. Claims: `sub, role, trainer_id, act?, jti`. The refresh token is 256-bit opaque, stored as SHA-256, TTL 30 d (Q-01.07 assumption), and rotated on every use.
4. **BR-004:** Reusing a consumed refresh token revokes the whole family.
5. **BR-005:** Only super_admin creates trainers. Trainers cannot register themselves.
6. **BR-006:** A player may link to many trainers. Every read of player data is scoped to one `trainer_id`, and there is no aggregation across trainers.
7. **BR-007:** A coach is active under exactly one trainer (partial unique index). Moving a coach deactivates the old row in the same transaction.
8. **BR-008:** Every dependent profile has an owner, and its age is 1–18. There are no independent minor accounts. Contact details of record live on the parent's profile.
9. **BR-009:** Purchase approvals expire at 48 h and cannot be resurrected. USD purchases always need approval; token spend needs approval if the per-child flag is set (default true).
10. **BR-010:** Impersonation never targets a super_admin, is capped at 60 min, audits every request, and blocks admin routes.
11. **BR-011:** Erasure anonymises in place and never runs `DELETE FROM users`. Every FK is `ON DELETE RESTRICT`.
12. **BR-012:** Email verification gates purchases and ShareLink redemption. It does not gate login (Q-01.05 assumption, documented in code).
13. **BR-013:** ShareLink invariants are enforced by CHECK constraints: `player_static` ⇒ no expiry and no max_uses; `coach_unique` ⇒ expiry set and `max_uses=1`. Codes are `secrets.token_urlsafe` with 22 characters.
14. **BR-014:** Domain code never calls `datetime.now()`. Time comes from an injected `Clock` Protocol.
15. **BR-015:** Outbound email is always a background job. Jobs take ids, are idempotent, and retry 5 times with backoff before going to dead-letter.
16. **BR-016:** IP and user-agent values are stored only as salted SHA-256 hashes.

## Security Requirements

- SEC-01: Secrets come from `pydantic-settings` and environment variables only. Signing keys use `<JWT_SIGNING_KEY>` from the environment. The algorithm must be pinned when decoding, to prevent `alg=none` and algorithm-confusion attacks.
- SEC-02: No f-string SQL. Only SQLAlchemy constructs.
- SEC-03: Uploads have a content-type allowlist, a size cap, random keys and a virus-scan hook point. SVG is sanitised.
- SEC-04: PII never appears in logs. The GDPR erasure test scans every table for the original email.
- SEC-05: Refresh, reset, verification and setup tokens are stored hashed only and compared in constant time.
- SEC-06: Every state-changing admin action writes an audit row through `AuditService` (an Epic-07 stub).

---

## Task Breakdown

### Delivery Phases

| Phase | Content | Stories / FRs |
|:---|:---|:---|
| **P0: Scaffolding** | uv dependencies, `src/` tree, settings, DB session, Alembic, error handler + exception mapping, `Clock`, structlog, test tiers (testcontainers), CI gates | — |
| **P1: Auth core** | users/profiles/refresh_tokens schema, argon2 + JWT in `core/security`, login/refresh/logout/reset/verify, `deps.py` (principal, role, tenant), rate limiting, `/me` GET/PATCH, forced password change | FR-001…014, FR-060 |
| **P2: Profile graph** | trainer/coach/player profiles, trainer_player_links, share_links + events, registration, dependents, child↔trainer links, availability and conflict check, coach invite, avatar, email change | US-01.02/03/04/08/09/10/11 |
| **P3: Admin** | directory, trainer provisioning, edit, deactivate/reactivate, GDPR erasure, impersonation + audit middleware | US-01.01/07/12/13 |
| **P4: Child & branding** | purchase approvals + expiry job, child login, ShareLink block for children, branding + public endpoint, camp conversion | US-01.05/06/14, FR-031 |

### Models (`src/models/identity.py`; all PKs UUIDv7; all rows have `created_at` and `updated_at`)

| Model | Key properties | Relations / constraints |
|:---|:---|:---|
| User | email (citext UNIQUE), password_hash, role, status, is_email_verified, must_change_password, last_login_at, deleted_at | 1:1 Profile; `ix_users_role_status` |
| Profile | first/last name, phone, avatar_key, school, timezone (IANA) | PK/FK user |
| TrainerProfile | business_name, slug UNIQUE, address, website, description, logo_key, brand colours CHAR(7) + CHECK | PK/FK user (the tenant root) |
| CoachProfile | trainer_id, bio, credentials, certifications JSONB, is_public, joined_at, **is_active** | FK trainer; partial unique `(user_id) WHERE is_active` |
| PlayerProfile | owner_user_id, login_user_id?, display_name, birth_date, gender, skill_level?, school, jersey_number, is_dependent, emergency contact, token_spend_requires_approval | FK users ×2; `ix_player_profiles_owner` |
| TrainerPlayerLink | trainer_id, player_profile_id, source, share_link_id?, linked_at, status | UNIQUE(trainer, player); `ix_tpl_trainer_status` |
| ShareLink | code UNIQUE, trainer_id, created_by, kind, target_email?, expires_at?, max_uses?, use_count, is_active | kind CHECKs |
| ShareLinkEvent | share_link_id, kind, occurred_at, ua_hash, ip_hash | FK share_link |
| AvailabilityWindow | subject_type, subject_id, weekday 0–6, start/end time, is_available | CHECK start<end; GiST EXCLUDE (see G-08) |
| PurchaseApproval | player_profile_id, parent_user_id, trainer_id, subject_type/id, amount_cents?, token_amount?, status, requested/responded/expires_at, parent_note | `ix_purchase_approvals_pending` |
| ImpersonationSession | admin_user_id, target_user_id, started/ended/expires_at, reason, jti | |
| UserErasure | original_user_id (no FK), original_email_hash, erased_by, reason, erased_at, legal_retention_until | |
| RefreshToken | user_id, family_id, token_hash UNIQUE, expires_at, consumed_at, revoked_at, ua_hash, ip_hash | partial index on family |
| OneTimeToken *(implied, missing from §7)* | user_id, purpose (reset / verify / setup / email_change), token_hash, expires_at, used_at | See G-07 |
| IdempotencyKey *(Conv §5)* | key, principal_id, endpoint, request_hash, response_status/body | UNIQUE(key, principal_id) |

### Services (`src/services/`)

| Service | Purpose | Methods |
|:---|:---|:---|
| AuthService | Credentials and sessions | login, refresh, logout, request_password_reset, confirm_password_reset, verify_email, resend_verification, change_password, switch_context |
| TokenService (`core/security`) | JWT and refresh primitives | issue_access, decode_access, issue_refresh, rotate, revoke_family |
| PasswordHasher (`core/security`) | argon2id + policy | hash, verify, dummy_verify, validate_policy |
| RateLimiter | Redis fixed window | hit(route_class, keys) → allow / RetryAfter |
| ProfileService | Own profile | get_me, update_me, start_avatar_upload, confirm_avatar, request_email_change, list_contexts |
| RegistrationService | ShareLink and camp registration | register_via_share_link, register_via_camp_submission |
| ShareLinkService | Issue, revoke, redeem, preview | issue, list, deactivate, preview, redeem_locked |
| PlayerService | Dependents and links | create_dependent, get/update/delete_dependent, add_trainer_link, remove_trainer_link, set_child_login |
| CoachService | Coach binding and public profile | redeem_coach_invite, update_public_profile |
| AvailabilityService | Windows and conflicts | replace_week, get_week, check_conflict (pure) |
| ApprovalService | Child purchase approvals | request, approve, deny, list_pending, expire_due |
| AdminUserService | Directory and lifecycle | list_users, provision_trainer, update_user, deactivate, reactivate, erase |
| ImpersonationService | Admin impersonation | start, exit, expire_due |
| BrandingService | Trainer branding | get, update, start_logo_upload, confirm_logo, public_branding (cached) |
| **Stubs / Protocols** | Cross-epic boundaries | `AuditService` (07), `RsvpGateway` (02), `PaymentGateway` (05), `CampSubmissionReader` (08), `EmailSender`, `ObjectStorage`, `JobQueue`, `Clock` |

Repositories are one per aggregate in `src/repositories/`. Tenant-scoped repositories require `trainer_id` and have no bare `get(id)`.

### Endpoints (`/api/v1`)

| Resource | Endpoints | Purpose | Phase |
|:---|:---|:---|:---|
| auth | POST `/auth/login`, `/refresh`, `/logout`, `/password-reset/request`, `/password-reset/confirm`, `/verify-email`, `/verify-email/resend` | Session | P1 |
| auth | POST `/auth/switch-context`, `/auth/setup`, `/auth/email-change/confirm` | Context, trainer setup, email change | P1/P2 |
| auth | POST `/auth/register` | ShareLink / camp registration | P2/P4 |
| auth | POST `/auth/impersonation/exit` | End impersonation | P3 |
| me | GET/PATCH `/me`; POST `/me/password`, `/me/email-change`; POST `/me/avatar/upload-url`, `/me/avatar/confirm`; GET `/me/contexts` | Own profile | P1/P2 |
| me | GET/PATCH `/me/coach-profile`; POST `/me/players/{id}/login` | Coach profile, child login | P2/P4 |
| trainer | GET `/trainer/coaches`, `/trainer/coaches/{id}/availability`; POST `/trainer/coaches/{id}/deactivate` | Coach organisation (D-08) | P2 |
| trainer | POST `/trainer/branding/logo/upload-url`, `/trainer/branding/logo/confirm` | Logo upload | P4 |
| public | GET `/public/coaches/{id}` | Public coach profile | P2 |
| admin | POST `/admin/users/{id}/resend-invite` | Re-issue trainer invite | P3 |

Authoritative HTTP contract: `specs/api-designer-spec.md`.
| me | GET/PUT `/me/availability` | Own availability | P2 |
| me/players | GET/POST `/me/players`; GET/PATCH/DELETE `/me/players/{id}`; PUT `/me/players/{id}/availability`; POST/DELETE `/me/players/{id}/trainers[/{trainer_id}]` | Dependents | P2 |
| me/approvals | GET `/me/approvals`; POST `/me/approvals/{id}/approve`, `/deny` | Approvals | P4 |
| trainer | GET/POST `/trainer/share-links`; DELETE `/trainer/share-links/{id}` | Invitations | P2 |
| trainer | GET `/trainer/players/{id}/availability` | Scheduling input | P2 |
| trainer | GET/PATCH `/trainer/branding` | Branding | P4 |
| public | GET `/public/share-links/{code}`; GET `/public/trainers/{slug}/branding` | Unauthenticated | P2/P4 |
| admin | GET `/admin/users`; POST `/admin/users/trainers`; GET/PATCH/DELETE `/admin/users/{id}`; POST `/{id}/deactivate`, `/{id}/reactivate`, `/{id}/impersonate` | Super Admin | P3 |

### Background Jobs (`src/jobs/identity_jobs.py`, ARQ)

`send_trainer_invite`, `send_welcome_email`, `send_verification_email`, `send_password_reset`,
`notify_parent_approval_request`, `notify_child_decision`, `notify_parent_share_link_blocked`, and the crons
`expire_purchase_approvals` (5 min), `expire_impersonation_sessions` (5 min) and `purge_expired_tokens` (nightly).
Idempotency keys follow §12.

### Testing Tasks

- **Unit** (`tests/unit/`): PasswordHasher policy; TokenService claims and expiry; `check_conflict` at minute boundaries; ShareLink validity rules; age computation; error mapping; services with fake repositories (Protocol) and a fixed `Clock`.
- **Integration** (`tests/integration/`, real Postgres): every repository; CHECK, UNIQUE, partial-index and GiST constraints; transactional rollback of trainer provisioning; refresh family revocation; GDPR erasure scan for plaintext; Alembic upgrade and downgrade; at least one test per job.
- **E2E** (`tests/e2e/`, `httpx.AsyncClient`): every US acceptance criterion; one `403` test per ❌ cell of the permission matrix; one cross-tenant `404` test per tenant-scoped route; child-forbidden `403`s; impersonation (audit row and header); `429` + `Retry-After`; refresh reuse.
- **Concurrency:** 20-way `coach_unique` redemption (exactly 1 success); 200-way static link redemption (0 lost writes); 10-way approve (exactly 1 effect).
- **Time boundaries:** 1 h reset, 24 h verify and setup, 48 h approval, 60 min impersonation, 7 d coach link. Each is tested on both sides with an injected `Clock`.
- **Load** (`tests/load/`, k6 or locust): NFR-001…004 against a seed of 10 000 users.

---

## Validation Checklist

- [x] All functional requirements are mapped to tasks (FR → phase → service/endpoint)
- [x] Happy path covered (per-US acceptance criteria)
- [x] Error cases identified (error codes listed per FR)
- [x] Edge cases considered (concurrency, time boundaries, idempotency, erased/inactive states)
- [x] Security requirements addressed (SEC-01…06, BR-001/003/004/016)
- [x] Performance requirements noted (NFR-001…005, including the argon2 sizing tension)
- [x] Testing strategy defined
- [ ] Gaps below resolved, which is needed before `/writing-plans` for the affected phases

---

## Gap Analysis

**Missing endpoints / contracts (spec defects)**
- [ ] **G-01: Trainer context switching.** `GET /me/contexts` exists, but nothing defines how a player obtains a token for another `trainer_id`. Options: a `POST /auth/switch-context {trainer_id}` that re-issues the token pair, or a `X-Trainer-Id` header checked against links on each request. This blocks P1 `deps.py`.
- [ ] **G-02: "Trainer manages own organisation's users"** (§3) has no endpoints in §8. Examples would be listing players and coaches, deactivating a coach, or setting `skill_level`. These may belong to Epic-03 (CRM); the boundary needs confirming.
- [ ] **G-03: Forced password change and trainer setup.** There is no `POST /auth/password/change` and no setup-token redemption endpoint (`POST /auth/setup`?), and it is unclear whether setup should also verify the email.
- [ ] **G-04: Child login provisioning.** No endpoint lets a parent set a child's credentials (for example `POST /me/players/{id}/login`). The child's email is also undefined; is a username or synthetic email allowed?
- [ ] **G-05: Coach public profile.** There is no endpoint to edit bio and certifications, and none to read a public coach profile.
- [ ] **G-06: Camp-submission registration.** There are no acceptance criteria, and the Epic-08 payload shape is unknown. The plan is to keep it a stub in P4.
- [ ] **G-07: Storage for one-time tokens** (reset / verify / setup / email-change) is not modelled in §7. Proposed: a `one_time_tokens` table (hashed, purpose, `used_at`) instead of Redis, so the records survive restarts and can be audited.
- [ ] **G-08: Coach availability read endpoint** ("readable by own trainer") is missing; possibly `GET /trainer/coaches/{id}/availability`.

**Spec inconsistencies / technical issues**
- [ ] **G-09: GiST `timerange`.** PostgreSQL has no built-in `time` range type. The exclusion constraint needs a custom `CREATE TYPE timerange AS RANGE (subtype = time)` plus the `btree_gist` extension, both added in the migration.
- [ ] **G-10: Age CHECK.** `CHECK (age_years(birth_date) BETWEEN 1 AND 18)` cannot be a CHECK constraint, because it depends on the current date and CHECK expressions must be immutable. Enforce it in the service with `Clock`. An age that passes 18 later does not make an existing row invalid; what happens to a dependent who turns 18 is unspecified.
- [ ] **G-11: `coach_profiles.is_active`** is referenced by the partial unique index but missing from the column list. It will be added. The index on `user_id` alone also makes `user_id` non-unique, so the table needs a surrogate PK, not "user_id PK".
- [ ] **G-12: PUT vs Conventions.** Conv §5 says "no PUT on resources", but the spec uses `PUT /me/availability` and `PUT /me/avatar`. The proposal is to accept PUT for full-collection replacement (availability) and to make avatar `POST /me/avatar/upload-url`. This needs confirming.
- [ ] **G-13: zxcvbn ≠ breach list.** Decide between a zxcvbn score only, or a HIBP k-anonymity check as well (an external call with its own latency, failure and privacy questions).
- [ ] **G-14: Refresh token transport.** The spec does not say whether the refresh token travels in the JSON body or in an `HttpOnly` cookie. This affects CSRF posture and the contract.
- [ ] **G-15: `X-Impersonated-By` header** exposes the admin's UUID to the impersonated session's client. Confirm this is acceptable, or send a boolean flag instead.
- [x] **G-16: Python 3.14 compatibility.** Check that `asyncpg`, `argon2-cffi`, `zxcvbn` and `arq` have 3.14 wheels before P0. `arq` maintenance status should also be checked. Resolved 2026-12-14: wheels resolve and install on 3.14 for fastapi, sqlalchemy, asyncpg, argon2-cffi, pyjwt, zxcvbn 4.5.0, cryptography, arq 0.28.0 (pins redis<6), alembic, structlog. `arq` is maintenance-only (#510), kept behind `JobQueue`.
- [ ] **G-17: Audit trail before Epic-07.** `AuditService` writes to an Epic-07 table that does not exist yet. Decide whether this epic creates a minimal `audit_log` table (the ownership then moves to Epic-07), or whether audit calls are no-ops until then. The latter would fail NFR-007.

**Open questions inherited from §14**
- [ ] Q-01.01 Skill-level enum: a fixed set or defined by the trainer (P2).
- [ ] Q-01.02 Age grouping: affects the Epic-02 query only (P2).
- [ ] Q-01.04 Which emails are required at launch (P1; affects the job list).
- [ ] Q-01.05 Verification gating. Assumed: it gates purchases and ShareLink redemption, not login.
- [ ] Q-01.06 Notify a coach about availability overrides (Epic-02).
- [ ] Q-01.07 Refresh TTL. Assumed: 30 d.
