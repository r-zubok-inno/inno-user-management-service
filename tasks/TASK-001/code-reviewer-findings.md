# Code Review — TASK-001 (P0 scaffolding + P1 auth core)

Reviewed: 2026-12-14, worktree `epic-01-user-management` (uncommitted working tree).

## Summary

Solid, security-conscious implementation. Transaction ownership is explicit (UnitOfWork + after-commit job flush),
refresh rotation uses `SELECT ... FOR UPDATE` with a grace window whose successor token is encrypted under a key
derived from the presented token, one-time tokens are consumed with atomic `UPDATE ... RETURNING`, Argon2 runs off
the event loop with a capacity limiter, and login uses a dummy verify against enumeration timing. Tenancy is deny-by-default.

No critical issues. 3 major, 8 minor.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- [ ] **Principal cache stale-write race** - `src/api/deps.py:175-195`. `_load_state` reads the user in a read
  transaction, then calls `cache.set` after the transaction ends. A concurrent writer (password reset, setup, status
  change) can commit and `invalidate()` between the read and the `set`, so the stale `PrincipalState` is written back
  and served for up to `principal_cache_ttl_seconds` (30 s). Under deactivation this means a disabled user keeps
  access for up to 30 s after invalidation. Fix: version the cache. Store a per-user generation counter
  (`INCR principal_gen:{user_id}` in `invalidate`), read it before the DB load, and write with a Lua/WATCH
  check that the generation is unchanged. A cheaper alternative is to `invalidate` both before and after the commit,
  but that still leaves a narrower window.
- [ ] **Client IP comes from `request.client.host` without proxy-awareness** - `src/api/deps.py:66`. Behind a
  load balancer or ingress, every request shares the proxy IP, so `LOGIN_PER_IP` (10/min) and `DEFAULT_PER_IP`
  (300/min) become global limits (a self-inflicted DoS), and `ip_hash` in refresh tokens/audit is meaningless.
  Fix: run Uvicorn with `--proxy-headers --forwarded-allow-ips=<trusted CIDRs>` (or `ProxyHeadersMiddleware`)
  and document it as a deployment requirement in config; never trust `X-Forwarded-For` unconditionally.
- [ ] **Grace replay refused by the guard is reported as token theft** - `src/services/sessions.py:131-143`
  (`_handle_consumed`). If a legitimate retry falls in the grace window but `guard(row)` is false (user deactivated,
  tenant link removed), the code revokes the family, writes `refresh.reuse_detected` and returns
  `REFRESH_REUSE_DETECTED`. Revoking is acceptable, but the audit trail records a false theft signal that security
  monitoring will act on. Fix: when `replay is not None` and the guard refuses, return `RotationInvalid()`
  (optionally revoke the family) without the reuse audit event.

### Minor (Consider)
- [ ] **Redundant query in `rotate`** - `src/services/sessions.py:112-116`. After flush the successor is re-selected
  by hash only to read its id. `_new_refresh_row` generates the `uuid7()` itself; return `(id, plaintext)` from it
  and drop the extra `SELECT` on the hot refresh path.
- [ ] **`change_password` rate limit counts every attempt, not only wrong guesses** - `src/services/auth.py:189`.
  Comment says "wrong guesses count toward 5/min", but `hit` runs before verification, so successful changes count
  too. Either move the hit into the failure branch (requires a check-then-increment primitive) or fix the comment.
- [ ] **Password-reset policy ignores user context** - `src/services/auth.py:118`. `change_password` passes
  `user_inputs=[user.email]` to zxcvbn, `confirm_password_reset` and `setup` do not, so a password derived from the
  email passes on these paths. Validate after loading the user (still before the hash, or hash inside the
  transaction), or accept the gap explicitly.
- [ ] **`confirm_password_reset` / `verify_email` do not check user status** - `src/services/auth.py:125,140`.
  A token issued while ACTIVE still works after the user is disabled. Low impact (login is blocked), but the
  password hash of a disabled account changes silently. Check `user.status is UserStatus.ACTIVE` as `setup` does.
- [ ] **Access tokens survive family revocation until expiry** - `src/api/deps.py:109-140`. `get_principal` does not
  check `family_id` revocation, so after logout / password change / reuse detection the access token stays valid for
  up to `access_ttl_seconds` (900 s). Likely an accepted trade-off of stateless JWTs; document it in the architecture
  spec, or add a Redis "revoked family" set with TTL = access TTL and check it in `get_principal`.
- [ ] **`LOGIN_PER_IDENTIFIER` enables targeted lockout** - `src/services/auth.py:77`. 5 attempts/min on a known
  email blocks that user's login for anyone. Standard trade-off; consider counting only failures, or keying on
  `(identifier, ip_hash)` with a looser global per-identifier ceiling.
- [ ] **Missing audit events** - `src/services/auth.py:75-101`. Login success/failure and logout produce no audit
  record while password reset/change/setup do. If the spec requires auth event auditability (fintech-style trail),
  add `auth.login_succeeded` / `auth.login_failed` (by user id only) and `auth.logout`.
- [ ] **Hardcoded fallback `"unknown"` IP** - `src/api/deps.py:66`. All clientless requests share one rate-limit
  bucket. Use a module constant and consider rejecting instead.

### Positive Notes
- Refresh-in-transaction returns `DomainError` instead of raising, so the family revocation commits before the error
  propagates (`src/services/auth.py:89-95`) — correct and well commented.
- One-time-token consumption is a single atomic `UPDATE ... RETURNING` with purpose + expiry predicates; supersede
  clears `delivery_ciphertext`, so the encrypted raw token does not outlive its usefulness (A2).
- Delivery ciphertext is bound to the row id via AES-GCM associated data; job payload carries only the row id.
- JWT decode pins `alg` and `kid`, requires core claims, and checks expiry against the injected clock.
- Argon2 dummy verify on unknown users; CPU work outside DB transactions; `CapacityLimiter` bounds thread usage.
- Rate-limit keys hash the subject so emails never land in Redis key names.
- Tenancy is deny-by-default with an explicit `SuperAdminScope` marker.
- Clear layering: routes -> services (own transactions) -> repositories; collaborators never open transactions.

## Verification Evidence
- `uv run pytest -q` -> 131 passed, 1 warning (4.89 s)
- `uv run ruff check .` -> All checks passed
- `uv run mypy src` -> Success: no issues found in 56 source files
- File naming: output is `code-reviewer-findings.md` (skill-prefixed).
- Note: all TASK-001 source is untracked/uncommitted in the worktree.

---

# P2 Phase A Review (2026-12-14): profile graph models, 0002 migration, factories

Scope: commits `9214286`, `a64a3ad` on `feature/epic-01-p2`.

## Summary
Solid schema work: DB-level invariants (share-link kind shape, one active coach row, half-open GiST exclusion) are enforced in Postgres and covered by targeted integration tests. Shared column helpers were extracted cleanly. Two schema-level integrity gaps should be closed now while 0002 is unreleased.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- [ ] **Tenant FKs point at `users.id`, not `trainer_profiles.user_id`** - `src/models/profiles.py` (`CoachProfile.trainer_id`, `TrainerPlayerLink.trainer_id`, `ShareLink.trainer_id`), `src/db/migrations/versions/0002_profile_graph.py` (`_user_fk(..., "trainer_id")`). The DB accepts a player or coach user as a tenant root, so tenant isolation rests only on service code. **Fix:** `ForeignKey("trainer_profiles.user_id", ondelete="RESTRICT")` for every `trainer_id`; free to change before 0002 ships.
- [ ] **No uniqueness for a player's own (non-dependent) profile** - `src/models/profiles.py` `PlayerProfile.__table_args__`. P2-D11 resolves tenant context through "`owner_user_id = user AND NOT is_dependent`"; two such rows (double submit, race on registration) make that lookup ambiguous (`scalar_one` failures or wrong context). **Fix:** `Index("uq_player_own_profile", "owner_user_id", unique=True, postgresql_where=text("NOT is_dependent"))` plus a migration test.

### Minor (Consider)
- [ ] `create_share_link(kind=COACH_UNIQUE)` with defaults violates `ck_share_links_kind_shape` (needs `target_email` and `expires_at`) - `tests/helpers.py`. Derive defaults for the coach kind or require them, so the factory never produces an invalid row.
- [ ] `ExcludeConstraint` defined twice (ORM model and raw SQL in migration) - `profiles.py` / `0002_profile_graph.py`. `compare_metadata` does not reliably diff exclusion constraints, so drift would go unnoticed. Add a test asserting `ex_availability_no_overlap` exists in `pg_constraint`, or comment the coupling.
- [ ] `player_profiles.emergency_contact` stores PII (name/phone) as plaintext JSONB - GDPR: confirm retention/erasure handling and whether it falls under the account-deletion flow.
- [ ] `trainer_profiles.slug` has no format CHECK (`^[a-z0-9-]+$`) - public URL component; validate at the boundary (P3 schema) and optionally in DB.
- [ ] `_grant_app_role` duplicates the 0001 grant logic - acceptable (migrations must be frozen), but `ALTER DEFAULT PRIVILEGES` in a future migration would remove the need to repeat it per revision.
- [ ] Partial unique index named `uq_coach_one_active_trainer` while the naming convention uses `uq_` for constraints - cosmetic.

### Positive Notes
- `enum_column` / `TimestampMixin` extraction removed three copies of the enum definition (DRY) with no schema drift.
- VARCHAR + named CHECK instead of native PG enums keeps future value additions cheap.
- Half-open `timerange(..., '[)')` with adjacency tests directly encodes G-09.
- `APP_DB_ROLE` validated against an identifier regex and quoted before GRANT - no injection path.
- Parametrised constraint tests cover both valid and invalid shapes; each test runs in a rolled-back transaction.

## Verification Evidence
- `uv run ruff check .` - All checks passed
- `uv run ruff format --check .` - 101 files already formatted
- `uv run mypy src tests` - no issues in 97 source files
- `uv run pytest -q` - 154 passed, 1 warning (pre-existing HMAC key-length warning in a test)

---

# P2 Phase A Re-review (2026-12-14): fixes in `1eb7f03`

## Summary
Both majors from the Phase A review are resolved correctly: every `trainer_id` (coach_profiles, trainer_player_links, share_links) now references `trainer_profiles.user_id` (the PK, so the FK target is valid) with `ON DELETE RESTRICT` in both ORM and migration; `uq_player_own_profile` partial unique index (`WHERE NOT is_dependent`) is in both places. Two minors (coach share-link factory defaults, exclusion-constraint catalog pin) were also closed. No xfail markers remain. No new critical or major issues.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- None.

### Minor (Consider)
- [ ] `tests/integration/test_migrations.py` `test__tenant_fk__rejects_user_without_trainer_profile` branches on `table` inside the test body. Parametrise over a per-table insert callable (or split into three tests) so each case has no conditional logic.
- [ ] Same test: `match="trainer_id"` is loose. Match the constraint name `fk_{table}_trainer_id_trainer_profiles` so the test proves the specific FK fired.
- [ ] `tests/helpers.py` `create_share_link` uses `datetime.now(UTC)` for the default expiry, while the suite has `FrozenClock`. Accept a clock/`now` parameter for deterministic tests.
- [ ] Hardcoded `"invitee@example.com"` default in the factory: fine for tests, but make it a module constant.
- Still open from the Phase A review: emergency_contact PII handling, slug format CHECK, `_grant_app_role` duplication, `uq_` naming on a partial index.

### Positive Notes
- ORM and migration stay in sync (same names, same `ondelete`), and the fix landed before 0002 shipped, so no data migration is needed.
- Negative tests for each tenant table plus a positive "own profile + many dependents" test pin both sides of the partial index.
- Existing migration tests were updated to insert real trainer profiles rather than loosening the constraint.

## Verification Evidence
- `uv run ruff check .` - All checks passed
- `uv run ruff format --check .` - 101 files already formatted
- `uv run mypy src tests` - no issues in 97 source files
- `uv run pytest -q` - 161 passed, 1 warning (pre-existing HMAC key-length warning)
- `grep -rn xfail tests` - no matches

---

# P2 Phase B review (d7d47d5..b096502) — 2026-12-14

## Summary
Link-based TenantContextService, family pinning / tenant override in `SessionService.rotate`, and `POST /auth/switch-context`. Logic is correct and well tested; replay guard now evaluates the successor's tenant (fixes a latent P1 gap). 0 Critical, 2 Major, 4 Minor.

## Issues Found

### Critical (Must Fix)
- none

### Major (Should Fix)
- [x] **No audit record for a context switch** - `src/services/auth.py:249` (`_switch_in_transaction`). Login/refresh/logout record audit events; a tenant switch changes which trainer's data the principal can reach and is not logged. Fix: `self._audit.record(..., action=CONTEXT_SWITCHED, metadata={"from": <old>, "to": trainer_id})` inside the transaction on the `Rotated` path (not on replay).
- [x] **Old access token remains valid under the previous tenant** - `src/api/v1/auth/routes.py:92`. After switching, the prior JWT keeps working for its tenant until expiry; `context_valid` stays true because the link still exists. Acceptable if documented as intentional (stateless access); otherwise invalidate the principal cache / bump the generation for that family. Decide and record in the spec.

### Minor (Consider)
- [x] Double link lookup per switch: `is_valid` pre-check plus `may_switch` guard both query on the fresh-rotation path - `src/services/auth.py:255-259`. The guard is only needed for grace replays; acceptable, but the pre-check could be dropped since the guard runs before consumption.
- [ ] No rate limit on `/auth/switch-context` (refresh token required, so low risk) - `src/api/v1/auth/routes.py:92`.
- [x] `own_profile_clause` is a public module-level function in a repository module; prefix with `_` unless reused elsewhere - `src/repositories/tenancy.py:49`.
- [x] `may_switch(_: RefreshToken)` ignores the row; comment explains it, but naming the param `_successor` would clarify the contract change in `_handle_consumed` (guard now receives the successor, not the presented row) - `src/services/auth.py:258`, `src/services/sessions.py:144`.

### Positive Notes
- Error raised after commit so reuse-triggered family revocation persists.
- `family_id` pinning prevents using another session's refresh token to switch.
- Replay carrying a different tenant is rejected as REFRESH_INVALID.
- `coach_trainer_id` `scalar_one_or_none` is safe: partial unique index `uq_coach_one_active_trainer`.
- Switch dependency uses gated principal without requiring `context_valid`, so a user with a stale context can still switch away.
- Integration tests run against real DB for tenancy rules; e2e covers grace retry, foreign session, roles.

## Verification Evidence
- `ruff check src tests`: All checks passed
- `mypy src`: no issues in 60 source files
- `pytest`: 169 passed

---

# P2 Phase B review-fix re-review (uncommitted on b096502) — 2026-12-14

## Summary
The fixes for the Phase B Major and Minor items are correct. The `auth.context_switched` audit runs only on the `Rotated` path, so a grace replay (`Replayed`) does not write a second record, and an e2e test covers this. Removing the guard is safe: `is_valid` runs in the same transaction just before `rotate`, and a replay whose tenant differs from the request is still rejected. 0 Critical, 0 Major, 4 Minor.

## Issues Found

### Critical (Must Fix)
- none

### Major (Should Fix)
- none

### Minor (Consider)
- [ ] `src/services/auth.py:280` — `str(outcome.previous_trainer_id)` writes the string `"None"` when the family had no tenant (first switch from a context-less session). Fix: `str(x) if x is not None else None` so the JSON holds `null`.
- [ ] `src/services/auth.py:273` — a switch to the tenant already in use (`from == to`) still writes an audit row. Either skip the audit when `previous_trainer_id == trainer_id` or record it on purpose. Decide and document.
- [ ] `src/services/sessions.py:130` — `Rotated(...)` is built with 5 positional args that include two `UUID | None` tenant fields next to each other, so swapping them would go unnoticed. Use keyword args. The `= None` default on `previous_trainer_id` also hides it when it is not passed. Make it required, since `rotate` is the only producer.
- [ ] `tests/e2e/test_switch_context.py:179-180` — the two POSTs do not assert `HTTPStatus.OK`, so a failing retry would still pass the audit assertion. Assert both statuses, and also check that the second response's `refresh_token` equals the first one's (an idempotent replay).
- Still open: no rate limit on `/auth/switch-context`.

### Positive Notes
- The audit check uses the type (`isinstance(outcome, Rotated)`), not a flag, so replay and real rotation stay clearly separate.
- `_allow_switch` is a named private function at the bottom of the module, and its docstring states the guard contract.
- The ADR-0002 addendum is accurate: the old access token is limited by the 15 min TTL, the link is checked per request, and the principal cache bound is 30 s.
- `_own_profile_clause` is private and has no other callers.

## Verification Evidence
- `uv run ruff check .` — All checks passed
- `uv run ruff format --check .` — 103 files already formatted
- `uv run mypy src tests` — no issues in 99 source files
- `uv run pytest -q` — 170 passed, 1 warning (HMAC key-length warning that was already there)
