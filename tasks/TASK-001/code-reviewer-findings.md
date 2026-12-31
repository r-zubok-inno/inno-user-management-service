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

---

# P2 Phase B minors + Task 8 review (4bcb25a, 3b2852e) — 2026-12-14

## Summary

All four Phase B re-review minors are fixed correctly: `from` is JSON `null` for a context-less family, a switch to the current tenant writes no audit row, `Rotated` is built with keyword args and `previous_trainer_id` is required, and the retry e2e test asserts both statuses and the replayed `refresh_token`. Task 8 (`translate_integrity_error` + `UnitOfWork` hook) is small, keeps PII out (only the constraint name is read), preserves the cause (`from exc`), discards queued jobs, and re-raises unknown violations unchanged. 0 Critical, 0 Major, 4 Minor.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- None.

### Minor (Consider)
- [ ] `src/db/errors.py:7,29` — the constraint name is parsed from the server message text with a regex. This depends on `lc_messages` being English and on the wording of each message. Under a localised server every violation falls through as an untranslated 500. **Fix:** read the structured field first: with asyncpg, `getattr(exc.orig.__cause__, "constraint_name", None)` (psycopg: `exc.orig.diag.constraint_name`). Keep the regex only as a fallback.
- [ ] `tests/integration/test_unit_of_work.py:38` — only the unique-violation message format is tested against a real Postgres. Exclusion (`conflicting key value violates exclusion constraint`) and check (`violates check constraint`) messages are tested only with hand-written strings in `tests/unit/test_db_errors.py`. **Fix:** add one integration case each for `ex_availability_no_overlap` and `ck_availability_windows_time_order`. This also covers the partial unique index `uq_coach_one_active_trainer`, which is an index, not a constraint.
- [ ] `src/db/session.py:43-51` — `self._queue.discard()` is repeated in both `except` branches. **Fix:** one `except BaseException as exc:` that calls `discard()`, then `if isinstance(exc, IntegrityError) and (translated := translate_integrity_error(exc)): raise translated from exc`, then `raise`.
- [ ] `src/db/errors.py:20-23` — `ck_availability_windows_time_order` maps to `VALIDATION_ERROR` without field details. Other `VALIDATION_ERROR` responses carry per-field `details`, so clients get a different shape. Either attach a `start_time` detail, or validate `start_time < end_time` at the P3 schema boundary so the DB check stays only as a backstop.

### Positive Notes
- The PII guard is explicit and has its own test (`message_never_echoes_row_values`).
- Unknown constraints re-raise the original `IntegrityError`, so a missing mapping is not silently turned into a misleading contract error.
- `_allow_switch` is a private module-level helper at the bottom of the module, with its reason documented. The ADR-0002 addendum records the pre-switch access-token window.

## Verification Evidence
- `uv run ruff check .` — All checks passed; `ruff format --check` — 105 files already formatted.
- `uv run mypy src tests` — no issues in 101 source files.
- `uv run pytest -q` — 180 passed, 1 warning (JWT test key length, pre-existing).

---

# Task 8 minors + Phase C Tasks 9-12 review (25839db..53c9c7b) — 2026-12-14

## Summary

The three Task 8 minors are fixed correctly. `_constraint_name` reads the asyncpg `constraint_name` first and keeps the regex only as a fallback. `UnitOfWork` now has a single `except BaseException` branch. Integration cases cover exclusion, check and partial-unique-index violations. The 0002 check constraints now use `op.f()`, so the naming convention no longer double-prefixes them. Phase C is clean: the ports are thin, the stubs fail with an explicit error, `/me/contexts` matches the spec (roles, shape, newest-first, D11 semantics), the cursor helpers turn bad input into a 422, and `OneTimeTokenIssuer` keeps decision A2 (the job receives only the row id). 0 Critical, 1 Major, 6 Minor.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- [ ] `src/services/factory.py:47-55` and `:805-811` — `OneTimeTokenIssuer` is now built in two places: `build_auth_service` and `ServiceBuilder._issuer`. `ServiceBuilder` also adds `_issuer`, `_cache` and `_audit`, which nothing calls yet (dead code / YAGNI; ruff does not flag unused private methods). These two construction paths will drift; for example, a key-rotation change made in one place only. **Fix:** make `build_auth_service` use a `ServiceBuilder` (or move auth construction into `ServiceBuilder.auth()`), so there is one place that builds the issuer. Add `_cache`/`_audit` in the task that first uses them.

### Minor (Consider)
- [ ] `src/core/pagination.py:229` — `decode_cursor` accepts a naive `datetime` (`"2026-12-14T12:00:00"`). The `(created_at, id) > (...)` comparison then depends on how the driver treats a naive value against `timestamptz`. **Fix:** reject the cursor when `created_at.tzinfo is None` (same `invalid_cursor` detail).
- [ ] `src/repositories/keyset.py:484` — the row-value comparison is index-friendly only if a composite `(created_at, id)` index exists (or a tenant-prefixed one, with the prefix in an equality predicate). Note this in the docstring, and check the index when the first paginated list query uses it (P3).
- [ ] `src/core/pagination.py` — the cursor carries no sort or filter fingerprint. A cursor from list A that is replayed on list B, or with other filters, silently returns a wrong page. This is acceptable for now; consider adding a short scope tag (`"s": "<endpoint>"`) before more than one list exists.
- [ ] `src/services/contexts.py:688` / `src/repositories/tenancy.py:516` — `ContextView` is `frozen=True` but holds a mutable `list[UUID]`. Prefer `tuple[UUID, ...]` in the view, and convert at the schema boundary. Also, `ContextItem(**asdict(view))` in `me/routes.py:157` deep-copies; `ContextItem.model_validate(view, from_attributes=True)` avoids that and keeps field mismatches loud.
- [ ] `tests/unit/test_db_errors.py:1390` — the test uses `# type: ignore[attr-defined]` to attach `constraint_name`. A tiny `class _DriverError(Exception): constraint_name = "uq_users_email"` avoids the ignore. Separately, no integration test proves that the *structured* path fires against real asyncpg: the UoW cases would also pass through the regex fallback. **Fix:** in one integration case, assert that `_constraint_name` returns the expected name with the regex patched to never match.
- [ ] `tests/e2e/test_me_contexts.py` — missing edge cases: a player with no active links (`items == []`), a parent whose only link is through a dependent (D11: there must be no context — this pins the decision), and a link to a trainer whose user is suspended (excluded).

### Positive Notes
- The new code keeps PII out of logs and errors: only the constraint name is read, and cursor errors do not echo the raw value.
- `UnconfiguredObjectStorage.url_for` returns `None`, not an error, so `/me/contexts` keeps working while P2-D5 is open. The I/O methods fail with `NOT_AVAILABLE`.
- `ContextService` runs 3 queries regardless of link count (batched `IN`, grouped profile ids), so there is no N+1.
- The `codec`/`redis`/`job_queue` fixtures were moved to the root conftest without changing behaviour. `OneTimeTokenIssuer` has its own integration tests for payload, the TTL as `timedelta`, and superseding.

## Verification Evidence
- `uv run ruff check src tests`: All checks passed. `ruff format --check`: 114 files already formatted.
- `uv run mypy src tests`: no issues in 114 source files.
- `uv run pytest -q`: 198 passed, 1 warning (JWT test key length, pre-existing).

# PATCH /me null guard to field_validator review (uncommitted on 11f43a5) — 2026-12-15

## Summary
Correct, minimal fix. `@field_validator(*_NOT_NULLABLE, mode="before")` runs only for keys the client sent
(`validate_default` is off), so omitted fields stay untouched and explicit `null` on `first_name`/`last_name`/`timezone`
fails with `loc=("body", "<field>")`; `src/api/errors.py:48` then maps it to `details[].field`. The previous
`model_validator` produced `loc=("body",)` and `field=None`. Service contract (`model_dump(exclude_unset=True)`)
is unchanged, so `phone`/`school` null-clearing still works. No critical or major issues. 0 critical, 0 major, 5 minor.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- None.

### Minor (Consider)
- [ ] **Dead `None` branch in `_known_timezone`** - `src/api/v1/me/schemas.py:46-49`. The before-validator now
  rejects `None` for `timezone` before the after-validator runs, so `if value is None: return None` is unreachable.
  Fix: drop the branch and type the validator `(cls, value: str) -> str`.
- [ ] **OpenAPI advertises `first_name`/`last_name`/`timezone` as nullable** - `src/api/v1/me/schemas.py:31-35`
  (pre-existing). `str | None` renders `anyOf: [string, null]`, but the API returns 422 for `null`. Generated clients
  will believe `null` is valid. Fix: keep `str | None` for the runtime sentinel but override the schema via
  `Field(json_schema_extra=...)`, or document the rule in the field `description`.
- [ ] **Empty-body test can pass vacuously** - `tests/e2e/test_me_routes.py:95`. The setup PATCH result is not
  asserted; if it fails, `before` holds the original profile and `PATCH {}` still equals it, so the test proves
  nothing about preserving set values. Fix: assert the setup status is 200 and
  `before.json()["profile"]["phone"] == "+375291112233"`.
- [ ] **Null-guard assertion is index-coupled and partial** - `tests/e2e/test_me_routes.py:123-124`. `responses[2:5]`
  depends on tuple order, and only `details[0]["field"]` is checked. Fix: split the null cases into a
  `pytest.mark.parametrize` test and assert the full detail, e.g.
  `response.json()["details"] == [{"field": name, "message": f"Value error, {name} cannot be null", "code": "value_error"}]`.
- [ ] **Spec documents a players PATCH null guard that does not exist yet** - `specs/api-designer-spec.md:603`.
  No `UpdateDependent`/players HTTP schema exists on this branch, and `PlayersService.update`
  (`src/services/players.py:127`) relies on the schema to reject `null` for `display_name` (otherwise
  `str(None)` == `"None"` would enter the duplicate check and `setattr` would write `NULL` to a required column).
  Fix: when the players routes land, reuse the same before-mode `field_validator` and its test obligation. Also,
  `tasks/TASK-001/verify-report.md` is stale (reports the field-name test as FAIL; it now passes) — re-run `/verify`.

### Positive Notes
- Root cause fixed at the right layer (schema), not by special-casing the error mapper.
- `mode="before"` gives a clean `value_error` rather than a misleading `string_type` error.
- New tests cover `last_name: null`, `timezone: null`, and the `PATCH {}` no-op obligation from the spec.
- Spec rationale explains why `model_validator` is wrong here (`field=null`), which prevents regressions.

## Verification Evidence
- `uv run ruff check src tests`: All checks passed.
- `uv run ruff format --check src tests`: 119 files already formatted.
- `uv run mypy src tests`: no issues in 119 source files.
- `uv run pytest -q`: 230 passed, 1 warning (incl. `tests/e2e/test_me_routes.py` 10/10).
- File naming: only `tasks/TASK-001/code-reviewer-findings.md` written (skill-prefixed).

# PATCH /me null guard re-review (test fixes applied, uncommitted on 11f43a5) — 2026-12-15

## Summary
Re-review after the minor fixes. The before-mode `field_validator` on `_NOT_NULLABLE` is correct: it runs only
for sent keys, yields `loc=("body", "<field>")`, and `src/api/errors.py:48` maps it to `details[].field`.
Two of the five earlier minors are resolved (empty-body test now asserts its setup; null cases parametrized
across all three fields). Three remain open; none block merge. 0 critical, 0 major, 3 minor.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- None.

### Minor (Consider)
- [ ] **Dead `None` branch in `_known_timezone` (still open)** - `src/api/v1/me/schemas.py:47-48`. Coverage confirms
  line 48 (`return None`) is never executed: the before-validator rejects `None` first. Fix: drop the branch and
  type it `(cls, value: str) -> str`. Brings `schemas.py` to 100% coverage.
- [ ] **Null-guard assertion still partial** - `tests/e2e/test_me_routes.py:140`. Only `details[0]["field"]` is
  checked; an extra spurious error (e.g. a second validator also firing) or a wrong `code` would pass. Fix:
  `assert response.json()["details"] == [{"field": field_name, "message": f"Value error, {field_name} cannot be null", "code": "value_error"}]`
  (matches the semantic-assertion rule in the global testing standard).
- [ ] **Spec ahead of code for players PATCH (still open, tracking only)** - `specs/api-designer-spec.md:603`.
  No players HTTP layer exists (`src/api/v1/` has only `auth`, `common`, `me`). When it lands, reuse the same
  before-mode validator for `display_name`/`birth_date`/`gender`/`token_spend_requires_approval`, otherwise
  `PlayersService.update` would `setattr` `None` onto required columns.

### Resolved since previous review
- Empty-body test asserts setup status and seeded `phone`/`school`, so `PATCH {}` equality is no longer vacuous.
- Null cases moved to `@mark.parametrize("field_name", ["first_name", "last_name", "timezone"])`, removing the
  index-coupled `responses[2:5]` slice.
- `verify-report.md` refreshed (233 passed, 13/13 in `test_me_routes.py`).

### Positive Notes
- Fix stays at the schema boundary; error mapper untouched.
- Forbidden-field / bad-timezone test narrowed to its real scope after extracting the null cases.
- Spec text now states the `field_validator` vs `model_validator` rationale for both `/me` and players PATCH.

## Verification Evidence
- `uv run ruff check .`: All checks passed. `uv run ruff format --check .`: 123 files already formatted.
- `uv run mypy .`: no issues in 119 source files.
- `uv run pytest -q tests/e2e/test_me_routes.py --cov=src/api/v1/me`: 13 passed; `schemas.py` 97% (missing line 48).
- `uv run pytest -q`: 233 passed, 1 warning (pre-existing JWT test key length).
- File naming: only `tasks/TASK-001/code-reviewer-findings.md` appended (skill-prefixed).

---

# Phase C review fixes + Task 13 review (3115d34, 80af6b7) — 2026-12-15

## Summary

All four Phase C items are fixed correctly. `OneTimeTokenIssuer` is now built only in `ServiceBuilder._issuer`; `build_auth_service`/`build_profile_service` are gone, and `_cache`/`_audit` now have callers (`auth()`, `players()`). `decode_cursor` rejects naive timestamps with the same `VALIDATION_ERROR`. `/me/contexts` has the three edge-case tests (no links, D11 dependent-only link, inactive trainer). Migration 0003 renames the double-prefixed 0001 check constraints through a new revision instead of editing the released 0001, and a catalog test pins the names. Task 13 matches the plan and FR-032/FR-033: an `_EDITABLE` allowlist on update (no mass assignment), `404` for foreign profiles and unlinked trainers (no enumeration), soft delete that deactivates links, and principal-cache invalidation for a child login. 0 Critical, 1 Major, 8 Minor.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- [ ] **External RSVP call runs inside the DB transaction while row locks are held** - `src/services/players.py:138-149` (`delete`) and `:170-175` (`_ensure_no_commitments`). `delete` takes `FOR UPDATE` on the profile and every active link, then calls `RsvpGateway.has_future_paid_commitments` once per link, one after another. With the stub this costs nothing. Once the Epic-02 adapter makes network calls, a slow or hanging RSVP service holds a pooled connection and the row locks for the whole time. That blocks concurrent link changes for this player and can use up the pool. The locks give no consistency benefit here, because they cannot stop a booking on the RSVP side anyway. Task 15 (link removal) will reuse the same pattern. **Fix:** (a) add a bounded timeout to the port contract (adapter-level `asyncio.timeout`, fail as `NOT_AVAILABLE`); (b) read the active trainer ids and check commitments *before* the locking transaction, then lock and deactivate; (c) add a batch port method `has_future_paid_commitments(player_profile_id, trainer_ids)` so a player with N links makes one call, not N. Record the remaining check-then-act gap against RSVP in the spec.

### Minor (Consider)
- [ ] `src/services/players.py:124-136` (`update`): keys outside `_EDITABLE` are ignored silently, and no test covers it. The allowlist is the mass-assignment control, so pin it with a test: `update(..., {"owner_user_id": other.id, "is_dependent": False})` must leave both fields unchanged. Raising `ValueError` on unknown keys would also catch route/schema drift; the schema already rejects extra fields.
- [ ] `src/services/players.py:124-136`: renaming a dependent, or changing their birth date, to match an existing sibling skips the `DUPLICATE_PLAYER` check, so the create-time rule can be bypassed through PATCH. FR-032 only says "create", so either run `has_duplicate` (excluding `player_id`) when `display_name`/`birth_date` change, or record that PATCH is exempt on purpose.
- [ ] `src/repositories/players.py:84`: `func.lower(col) == display_name.lower()` mixes Python and Postgres case folding, which differ for some Unicode input (for example `ẞ`, Turkish `İ`, depending on collation). Use `func.lower(PlayerProfile.display_name) == func.lower(display_name)`. Also consider trimming and collapsing whitespace, so `"Mia  Doe "` counts as the same name as `"Mia Doe"`.
- [ ] `src/services/players.py:148-149` (`delete`): a dependent with a child login keeps an ACTIVE `users` row and live refresh families. The child loses all contexts (the profile is inactive), but can still authenticate and rotate. Revoke the child's refresh families in the same transaction (or set the login user INACTIVE) when Task 16 lands, and add a test.
- [ ] `tests/integration/test_player_service.py:146-160`: all three dependents are created inside the test's outer transaction, so `created_at = now()` is the same for each. Ordering therefore rests only on the uuid7 `id` tiebreaker, and the test would not detect a wrong `created_at` sort. The second page is also never fetched. Advance created_at explicitly (or insert through the factory with distinct timestamps) and follow `cursor` to the last page, asserting `None`.
- [ ] Missing service tests: `delete` deactivates links (`status=INACTIVE`) and calls `PrincipalCache.invalidate` for a child login; `delete` by a child login returns `CHILD_FORBIDDEN`; `create` with a duplicate in `trainer_ids` makes a single link (`dict.fromkeys`).
- [ ] `src/repositories/players.py:35,62,124`: `own_profile`, `get_linked_player` and `get_link` have no callers yet (they belong to Tasks 15-16). This is the same YAGNI point raised for `_cache`/`_audit` in the Phase C review: add them in the task that first uses them, so they arrive with tests.
- [ ] `src/services/factory.py:41`: the `ServiceBuilder` docstring ("every service added after P1") is out of date now that `auth()` and `profile()` live there. Change it to "single per-request construction point for all services".
- Still open from earlier reviews: `PlayerView.links` / `ContextView` hold mutable lists in frozen dataclasses; plaintext `emergency_contact` PII (GDPR erasure is P3); no rate limit on `/auth/switch-context`.

### Positive Notes
- `create` checks `trainer_ids ⊆ player_trainer_ids(owner)` and returns `404` (not `403`) for a foreign or unknown trainer. This meets FR-032 and does not reveal whether a trainer exists.
- `get_owned_dependent` puts ownership, `is_dependent` and `is_active` into one predicate. A parent's own (non-dependent) profile cannot be edited or deleted through `/me/players/{id}`.
- `delete` checks commitments on every link before it changes anything, so a blocked delete leaves no partial deactivation. It uses `populate_existing` with `FOR UPDATE` to avoid stale identity-map state, and invalidates the cache after commit.
- `list_dependents` runs 2 queries per page whatever the page size (`links_for` batches with `IN`), so there is no N+1.
- `age_in_years` is a pure function. Its tests cover boundary days, a future date and a leap-day birthday, and the service takes "today" from the injected `Clock`.
- 0003 is a forward migration with a symmetric downgrade. The f-string SQL uses only module constants, so there is no injection path.

## Verification Evidence
- `uv run ruff check .` — All checks passed
- `uv run ruff format --check .` — 123 files already formatted
- `uv run mypy src tests` — no issues found in 119 source files
- `uv run pytest -q` — 221 passed, 1 warning (JWT test key length, already present before these commits)
- File naming: findings appended to `tasks/TASK-001/code-reviewer-findings.md` (skill-prefixed).

---

# Task 13 review fixes (uncommitted, worktree `feature/epic-01-p2`) — 2026-12-15

## Summary

The Major and four of the Minor items from the previous review are addressed. `delete` now runs in three phases: an unlocked read of trainer ids, an RSVP check with no transaction open, then a locked re-read that deactivates only if no new link appeared, with up to 3 attempts. The RSVP port takes `trainer_ids: Sequence[UUID]` (one call per player) and the call is bounded by `asyncio.timeout` mapped to `NOT_AVAILABLE`. `PATCH` runs the duplicate check (excluding self) when name or birth date change. `has_duplicate` folds case on both sides in Postgres. Tests now pin the `_EDITABLE` allowlist, PATCH duplicates, one batched RSVP call outside a transaction, the timeout path, link deactivation plus cache invalidation, child-login `CHILD_FORBIDDEN` and `trainer_ids` dedup. 0 Critical, 2 Major, 5 Minor.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- [ ] **Explicit `null` in PATCH breaks invariants; the new duplicate check hides it with `str()`** - `src/services/players.py:138-154`. `UpdateDependent` (spec line 564) declares `display_name`, `birth_date` and `gender` as `X | None = None`, so `model_dump(exclude_unset=True)` passes an explicit `null` through. Results: `{"birth_date": null}` skips `_check_age` (it only runs for `isinstance(..., date)`), falls back to the old birth date for the duplicate check, then `setattr` writes `None`. `player_profiles.birth_date` is nullable (`src/models/profiles.py:98`), so a dependent ends up with no birth date and the 1-18 rule is bypassed. `{"display_name": null}` runs the duplicate check against the literal string `"None"` (`str(new_name)`), then fails the NOT NULL constraint at flush, which gives a 500 unless the UoW translates not-null violations. `{"gender": null}` fails the same way. The `setter` loop itself predates this change, but this change touches the block and the `str()` call hides the type mismatch from mypy. **Fix:** reject `None` for non-nullable fields before applying changes, for example `_NON_NULLABLE = frozenset(("display_name", "birth_date", "gender"))` and raise `DomainError(ErrorCode.VALIDATION_ERROR, ...)` with field details when `changes.get(name) is None` for a key in that set and present in `changes`. Alternatively, add a `model_validator` on `UpdateDependent` when the route is built, but keep the service guard because the service is the invariant owner. Narrow `new_name` with `isinstance(..., str)` instead of `str(...)`. Add tests for all three fields.
- [ ] **Contract drift: the spec does not reflect the new behaviour** - `specs/api-designer-spec.md:600-601`. `PATCH /me/players/{id}` lists `200, 404, 422` only, with no `409 DUPLICATE_PLAYER` and no `allow_duplicate` query parameter, although the service now has both. `DELETE` does not list `502 NOT_AVAILABLE` (RSVP timeout and "links keep changing"). The previous review also asked to record the remaining RSVP check-then-act gap in the spec. At the moment it is only in a docstring, and no spec or plan mentions it. **Fix:** update the PATCH and DELETE rows, and add the check-then-act gap and the 3 s RSVP budget to the Epic-02 boundary section (P2-D6), so Epic-02 knows it has to close the gap on its own side.

### Minor (Consider)
- [ ] The retry loop in `delete` (`src/services/players.py:165-181`) has no test. Neither the "new link appeared between phase 1 and phase 3, then re-check" path nor the exhaustion path (`NOT_AVAILABLE` after `_DELETE_ATTEMPTS`) is covered, and this is the part of the fix most likely to regress. `FakeRsvpGateway.on_call` is synchronous, so it cannot insert a link. Make it `Callable[[], Awaitable[None]]` (or add an async hook), use it to call `link_player(...)` on the first call, and assert `len(rsvp.calls) == 2` plus the second call's trainer set. For exhaustion, insert a link on every call and assert the error code and that the profile is still active.
- [ ] `src/services/players.py:181`: "Links keep changing" uses `NOT_AVAILABLE`, which maps to `502 BAD_GATEWAY` (spec: "cross-epic gateway stub"). This is local write contention, not an upstream failure, so a client or a gateway retry policy will read it the wrong way. Use a 409 code (for example `INVALID_STATE_TRANSITION`, or a dedicated `CONCURRENT_MODIFICATION`), or `503` with `Retry-After`.
- [ ] `src/services/players.py:207-213`: only `TimeoutError` is translated. A real Epic-02 adapter raises transport errors (connection refused, 5xx), and these will surface as `500 INTERNAL_ERROR`. State in the `RsvpGateway` docstring that adapters must raise `DomainError(NOT_AVAILABLE)` for transport failures, or catch the adapter's base exception here once one exists. Note also that a 3 s timeout inside an HTTP request with its own deadline leaves little headroom; this is fine for now, but it belongs in the spec (see Major 2).
- [ ] `src/services/players.py:17-20` and the timeout test: `_RSVP_TIMEOUT_SECONDS`/`_DELETE_ATTEMPTS` are inserted between `MIN_AGE` and `MAX_AGE`, which splits the pair (keep public constants first, then private). The test changes the timeout with `monkeypatch.setattr(players_module, "_RSVP_TIMEOUT_SECONDS", 0.01)`, which ties it to a private module attribute. Inject `rsvp_timeout: timedelta` through the `PlayerService` constructor (set in `ServiceBuilder`, overridable from config) and drop the monkeypatch.
- [ ] `src/services/players.py:143-151`: `identity_changed` compares names case-sensitively, while the duplicate rule is case-insensitive. A case-only rename (`"Mia Doe"` -> `"MIA DOE"`) of a profile that was force-created as a duplicate raises `DUPLICATE_PLAYER` unless `allow_duplicate=True`. That is defensible, but decide it on purpose and pin it with a test, or compare `casefold()` values so a case-only rename does not re-trigger the check. Whitespace normalisation (raised in the previous review) is still open.

### Positive Notes
- The three-phase `delete` is correct. Phase 3 re-reads with `FOR UPDATE` and `populate_existing`, compares `current ⊆ checked` (a removed link does not force a retry, only an added one), and invalidates the cache after commit. `for ... else` keeps `login_user_id` bound, and mypy agrees.
- `active_links(for_update=False)` makes the lock opt-in instead of hard-wired, which matches the query-options-as-keywords rule.
- `has_duplicate` builds conditions as a list applied once with `.where(*conditions)`, and `exclude_player_id` keeps the create path unchanged.
- The "outside a transaction" test is meaningful, not decorative: `ServiceBuilder` shares `db_session`, so `db_session.in_transaction()` inside the RSVP hook observes the service's real transaction state.
- The mass-assignment test uses `cast` to simulate schema drift, and it asserts that `owner_user_id`, `is_dependent` and `is_active` stay unchanged while an allowed key (`jersey_number`) is applied. This proves the allowlist filters rather than rejects everything.
- The timeout test asserts the profile is still active after the failure, so a partial deactivation would be caught.

## Verification Evidence
- `uv run ruff check .`: all checks passed
- `uv run ruff format --check .`: 123 files already formatted
- `uv run mypy src tests`: no issues found in 119 source files
- `uv run pytest -q`: 229 passed, 1 warning (JWT test key length, already present before this change)
- File naming: findings appended to `tasks/TASK-001/code-reviewer-findings.md` (skill-prefixed).

---

# Task 14 review: `/me/players` CRUD routes (uncommitted, worktree `feature/epic-01-p2`) — 2026-12-15

## Summary

The routes follow the existing `/me` pattern: thin handlers, `require_role(Role.PLAYER)` (which already includes the password-change gate), the service comes from `ServiceBuilder` through `get_player_service`, and `PATCH` passes `model_dump(exclude_unset=True)`. `allow_duplicate` reaches the service on both POST and PATCH. Ownership, the `_EDITABLE` allowlist and the 404-not-403 rule stay in the service, so the HTTP layer adds no authorization gaps. The previous Major about explicit `null` in PATCH is now handled at the schema boundary with a `model_validator`. That validator does not meet the pending spec rule, though (see Major 1), and the spec edits that make this rule are not on this branch (see Major 2). 0 Critical, 2 Major, 6 Minor.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- [ ] **The null guard is a `model_validator`, so `422` details have `field: null`** - `src/api/v1/me/player_schemas.py:41-46`. A `ValueError` raised in a `mode="after"` model validator has `loc == ("body",)`. The validation handler builds `field` from `loc[1:]` (`src/api/error_handlers.py:48`), so `PATCH {"gender": null}` returns `details[0].field = None`. The spec update for this endpoint (uncommitted, main checkout `specs/api-designer-spec.md`, PATCH null rule) requires a `field_validator` because a `model_validator` "yields `field=null`", and it requires `details[].field` to name the field. The e2e test (`tests/e2e/test_me_players.py:114,125`) checks only the status code, so it misses this. **Fix:** replace it with `@field_validator("display_name", "birth_date", "gender", "token_spend_requires_approval")` that raises on `None`. Pydantic runs field validators only for keys the client sent, so omitted fields stay untouched. Assert `null_required.json()["details"] == [{"field": "gender", ...}]`, and add the spec's test obligations: `PATCH {"school": null}` clears it, `PATCH {}` changes nothing.
- [ ] **The spec and the code live in different checkouts, and PATCH `allow_duplicate` is still undocumented** - The spec edits that list PATCH `409 DUPLICATE_PLAYER` and DELETE `502 NOT_AVAILABLE`, and that define the PATCH null rule, sit uncommitted in the main checkout on the same branch name. They are not in this worktree, so a commit from here ships routes whose contract is in no commit. Even the updated PATCH row still has `-` in the Query column, but the route accepts `allow_duplicate: bool = false` (`src/api/v1/me/players.py:102`). **Fix:** move the spec diff into this worktree (a patch, or a WIP commit cherry-picked across; not a bare `git stash`), add `allow_duplicate: bool = false` to the PATCH row, and commit it together with the routes.

### Minor (Consider)
- [ ] `src/api/v1/me/players.py:80,93,117`: the OpenAPI `responses=` lists are incomplete. GET/PATCH/DELETE `/{player_id}` and POST leave out `UNAUTHENTICATED`, `FORBIDDEN` and `PASSWORD_CHANGE_REQUIRED`, all of which `require_role` can return. PATCH leaves out `VALIDATION_ERROR`, and DELETE leaves out `NOT_AVAILABLE` (502), which the spec now lists. Generated clients and contract tests take their error surface from this list. **Fix:** declare a shared `_AUTH_ERRORS = (ErrorCode.UNAUTHENTICATED, ErrorCode.FORBIDDEN, ErrorCode.PASSWORD_CHANGE_REQUIRED)` once and splat it into every route, then add the missing codes per route.
- [ ] `src/api/v1/me/player_schemas.py:9,71`: the API schema module imports `LinkRow` from `src.repositories.players`. That makes the route layer depend on the query layer, which breaks the Routes -> Controllers -> Services -> Queries direction. The service already re-exposes the type through `PlayerView.links`. **Fix:** re-export `LinkRow` from `src.services.players` (or define a service-level `LinkView`) and import it from there.
- [ ] `src/api/v1/me/player_schemas.py:59-60`: `PlayerProfileResponse.birth_date`/`gender` are `X | None`, while the spec declares them non-null. Dependents always have both (create requires them, and PATCH now rejects `null`), so the OpenAPI schema tells clients about a null case that cannot happen. Either make them non-optional (the profile model is shared with own profiles, which may lack them, so this needs a narrowing step in `to_player_response`), or change the spec to say nullable on purpose.
- [ ] `src/api/v1/me/players.py:59,102`: `allow_duplicate` is a bare `bool = False`, so OpenAPI shows no description. Use `Annotated[bool, Query(description="Create/rename even if a dependent with the same name and birth date exists")]`. Separately, P2-D4 ignores `Idempotency-Key`. A client that retries a timed-out `POST ?allow_duplicate=true` therefore creates a second dependent, with no server-side guard. That is acceptable under P2-D4, but say so in the spec row ("header ignored until P4") instead of "accepted".
- [ ] Missing HTTP-level tests in `tests/e2e/test_me_players.py`: another parent's dependent returns `404` on GET/PATCH/DELETE (an IDOR check at the boundary; the service test does not prove that the route passes `principal.user_id` and not something else), `trainer_ids` with an unlinked trainer returns `404`, a child login gets `403 CHILD_FORBIDDEN` on POST/DELETE, and a round trip of `emergency_contact` (`model_dump` -> JSONB -> `EmergencyContact(**...)`). `too_old` (line 77) asserts `error_code` but not the `422` status.
- [ ] `tests/e2e/test_me_players.py:117-126`: the pagination test has the same weakness as the service test raised earlier. `db_session` joins one outer transaction (`tests/conftest.py:143-157`), so every POST gets the same `now()` for `created_at`, and the order comes only from the uuid7 tiebreaker. A wrong `created_at` sort direction would still pass. Freeze or advance distinct timestamps per insert, or accept the limitation explicitly in a comment.

### Positive Notes
- Handlers contain no business logic. Request-to-domain mapping (`NewDependent`) happens at the boundary, and the service receives no Pydantic models.
- `StrictRequest` (`extra="forbid"`, `str_strip_whitespace`) together with `min_length=1` means a whitespace-only `display_name` and unknown fields such as `role` are rejected at the boundary. The e2e test covers the `role` case.
- `delete` returns a bare `Response(204)` with `response_class=Response`, so FastAPI does not serialise a `null` body.
- The PATCH duplicate test checks both the blocked and the `allow_duplicate=true` paths through HTTP, which pins the query-parameter wiring end to end.
- The trainer-role `403` and bad-cursor `422` tests cover the role gate and the cursor validation at the boundary.
- `list_players` maps through `to_player_response` over a 2-query page (no N+1 added at the route layer).

## Verification Evidence
- `uv run ruff check .`: all checks passed
- `uv run ruff format --check .`: 126 files already formatted
- `uv run mypy src tests`: no issues found in 122 source files
- `uv run pytest -q`: 234 passed, 1 warning (JWT test key length, already present before this change)
- File naming: findings appended to `tasks/TASK-001/code-reviewer-findings.md` (skill-prefixed).

---

# Task 14 re-review: null guard, spec move, OpenAPI error lists (uncommitted, worktree `feature/epic-01-p2`) — 2026-12-15

Scope: `src/api/v1/me/player_schemas.py`, `src/api/v1/me/players.py`, `src/api/providers.py`, `src/api/v1/router.py`, `tests/e2e/test_me_players.py`, `specs/api-designer-spec.md` (diff now in this worktree).

## Summary
The Task 14 Major 1 is fixed correctly. `UpdateDependent` now uses `@field_validator(*_NOT_NULLABLE)`, so `PATCH {"gender": null}` returns `details[0].field == "gender"`, and the e2e test asserts this. The spec diff is now in this worktree. However, the moved spec also rewrites the `PATCH /me` (`UpdateMe`) rule to require a `field_validator`, while `UpdateMe` still uses the `model_validator` (`field: null`). The matching `/me` test update is still only in the main checkout. Committing from here would ship a spec that the code does not satisfy. PATCH `allow_duplicate` is still missing from the spec, and the auth error codes are still missing from the OpenAPI lists. No critical issues. 2 major, 4 minor.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- [ ] **The spec now requires a `field_validator` for `UpdateMe`, but the code still uses a `model_validator`** - `specs/api-designer-spec.md:400` vs `src/api/v1/me/schemas.py:49-54`. The new spec text says `null` for `first_name`/`last_name`/`timezone` returns `422` "with `details[].field` naming the field", using a `field_validator`. `UpdateMe._required_fields_cannot_be_null` is still `@model_validator(mode="after")`. Its error `loc` is `("body",)`, so `src/api/errors.py:48` produces `field=None`, which is the defect just fixed for dependents. The test that would catch it (`test__me_patch__empty_body_changes_nothing`, plus the `details[0].field` assertions for the three null cases) sits uncommitted in the **main checkout** `tests/e2e/test_me_routes.py`. It is not in this worktree, and it would fail against the current `UpdateMe`. This repeats the cross-checkout drift from the previous review in the other direction. **Fix:** in `src/api/v1/me/schemas.py`, replace the model validator with `@field_validator(*_NOT_NULLABLE)` that raises on `None`, the same pattern as `UpdateDependent`. Then drop the unused `model_validator`/`Self` imports. `_known_timezone` already returns `None` for `None`, so check how the two validators on `timezone` are ordered: either merge them, or make the null check run first. Bring the `test_me_routes.py` diff into this worktree and commit all three together. Afterwards, discard the main checkout's now-duplicate `specs/`/`tests/` edits, so the two checkouts do not diverge again. That step is for the user, because it deletes uncommitted work.
- [ ] **PATCH `allow_duplicate` is still undocumented** - `specs/api-designer-spec.md:601`. The PATCH row's Query column is still `-`. The route accepts `allow_duplicate: bool = False` (`src/api/v1/me/players.py:107`), and the e2e test uses it (`test__me_players__patch_rename_to_duplicate_needs_allow_duplicate`). The 409 description in the same row ("collides with another dependent") implies an override but does not name it. This was the second half of Task 14 Major 2. **Fix:** set the Query cell to `allow_duplicate: bool = false`.

### Minor (Consider)
- [ ] **OpenAPI error lists still leave out the auth codes** - `src/api/v1/me/players.py:46-52,80,95-100,119-124`. VALIDATION_ERROR (PATCH) and NOT_AVAILABLE (DELETE) were added. POST, GET `/{id}`, PATCH and DELETE still do not declare `UNAUTHENTICATED` (401), `FORBIDDEN` or `PASSWORD_CHANGE_REQUIRED` (403), all of which `require_role(Role.PLAYER)` can return. GET `/me/players` leaves out `PASSWORD_CHANGE_REQUIRED`. The spec does list `401, 403 PASSWORD_CHANGE_REQUIRED` for `PATCH /me`. The task summary says the error lists are "completed", but they are not. **Fix:** add `_AUTH_ERRORS = (ErrorCode.UNAUTHENTICATED, ErrorCode.FORBIDDEN, ErrorCode.PASSWORD_CHANGE_REQUIRED)` and pass `error_responses(*_AUTH_ERRORS, ...)` on all five routes. A small test that walks `app.openapi()["paths"]` under `/api/v1/me/players` and checks that `"401"` is present would stop this from regressing.
- [ ] **The spec's PATCH test obligation is not met** - `tests/e2e/test_me_players.py`. The spec (line 603) requires "PATCH `{"school": null}` clears it, PATCH `{}` changes nothing". Neither case is tested. They are the counterpart of the guard that just changed: they prove that `field_validator` does not also reject nullable fields, and that `exclude_unset` does not write defaults. **Fix:** create a dependent with `school`/`jersey_number`/`emergency_contact` set, PATCH `{"school": null, "jersey_number": null, "emergency_contact": null}` and assert all three are `None`, then PATCH `{}` and assert `response.json() == before.json()`. Mirror the new `/me` test.
- [ ] **The null-guard assertion is partial and covers one of four fields** - `tests/e2e/test_me_players.py:136`. `details[0]["field"] == "gender"` does not check that exactly one error is returned, and `display_name`, `birth_date` and `token_spend_requires_approval` have no test. `birth_date: null` is the case that matters most: it is the age-rule bypass from the Task 13 review. **Fix:** parametrise over `_NOT_NULLABLE` and assert `[detail["field"] for detail in response.json()["details"]] == [field]`.
- [ ] **The validator signature uses `object`** - `src/api/v1/me/player_schemas.py:42`. `field_value: object -> object` is correct, but it goes against the guideline to avoid `object` unless needed. A shared validator over mixed field types does need a wide type, so this is acceptable. A `TypeVar` (`def _f[T](cls, field_value: T | None, info: ValidationInfo) -> T`) would keep the narrowing explicit. Optional.
- Still open from the Task 14 review: the `LinkRow` import from the repository layer in `player_schemas.py`, nullable `birth_date`/`gender` in `PlayerProfileResponse` against the spec, no description on the `allow_duplicate` Query, the IDOR/child-login/`emergency_contact` round-trip e2e tests, and the pagination test that depends on the uuid7 tiebreaker.

### Positive Notes
- `field_validator(*_NOT_NULLABLE)` is the right tool. Pydantic does not run it for omitted keys (no `validate_default`), so `exclude_unset` semantics stay intact, and `loc` carries the field name without changes to the error handler.
- The e2e test now asserts `details[0].field`, which closes the exact gap that let the `model_validator` regression through.
- The spec now documents the PATCH `409 DUPLICATE_PLAYER` trigger condition, `502 NOT_AVAILABLE` on both DELETE endpoints, and the reason for choosing `field_validator` over `model_validator`. A later refactor is unlikely to undo it unknowingly.
- `error_responses` groups `VALIDATION_ERROR` and `INVALID_AGE` under one `422` entry, so the OpenAPI output stays valid with several codes on one status.

## Verification Evidence
- `uv run ruff check .`: all checks passed
- `uv run ruff format --check .`: 126 files already formatted
- `uv run mypy src tests`: no issues found in 122 source files
- `uv run pytest -q`: 234 passed, 1 warning (JWT test key length, already present)
- Main checkout (`/home/r_zubok/work/courses/inno-user-management-service`): `git status` shows uncommitted `specs/api-designer-spec.md` (the same diff) and `tests/e2e/test_me_routes.py` (+20/-1, not in the worktree).
- File naming: findings appended to `tasks/TASK-001/code-reviewer-findings.md` (skill-prefixed).

---

# Task 14 third review: `/me/players` CRUD (uncommitted on `0d0220d`, worktree `feature/epic-01-p2`) — 2026-12-23

Scope: `src/api/v1/me/players.py`, `src/api/v1/me/player_schemas.py`, `src/api/providers.py`, `src/api/v1/router.py`, `tests/e2e/test_me_players.py`, `specs/api-designer-spec.md`.

## Summary
The routes are correct and the gates pass. The main problem is the base: this branch has no commits of its own beyond `development` and is 26 commits behind it, and `development` does not have the `/me/players` routes. The work exists only as uncommitted files here. In a scratch export of `development` with these routes wired in, the full suite passes, so the code itself is compatible. 0 Critical, 2 Major, 7 Minor.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- [ ] **The change sits on a stale base and does not apply to `development`** - `src/api/providers.py`, `src/api/v1/router.py`, `specs/api-designer-spec.md`. `HEAD` (`0d0220d`) is an ancestor of `development` (`6c49fa9`), 26 commits behind. A dry-run patch onto `development` rejects every hunk in `providers.py` and `router.py` (the admin and trainer wiring landed at the same lines). The spec hunks are already there. `code-reviewer-findings.md` was also appended to on both sides. **Fix:** commit the work, then bring in `development`. Keep both sides in `providers.py`/`router.py`, take the `development` version of the spec, keep both sets of findings, and rerun the gates on the result.
- [ ] **`EmergencyContact` accepts blank values and silently drops unknown keys** - `src/api/v1/me/player_schemas.py:14`. It extends `BaseModel`, not `StrictRequest`, and has no `min_length`. Reproduced: `PATCH {"emergency_contact": {"name": "", "phone": "   ", "bogus": 1}}` returns `200` and stores the blank name and phone. A parent can believe a child has an emergency contact when none is usable, and a misspelled `relationship` key is lost without an error. The code matches the spec model, so the spec needs the same change. **Fix:** use a request model based on `StrictRequest` with `min_length=1` on `name` and `phone`, and update the spec. Keep the response model lenient: it is built from stored rows, and strict validation there would turn an old blank row into a `500`.

### Minor (Consider)
- [ ] **PATCH `allow_duplicate` is still undocumented** - `specs/api-designer-spec.md:600`; the row on `development` has the same gap. Set the Query cell to `allow_duplicate: bool = false`. Downgraded from Major: the parameter works and is tested, only one table cell is missing.
- [ ] **OpenAPI error lists still leave out auth codes** - `src/api/v1/me/players.py`, every `responses=`. The list route lacks `PASSWORD_CHANGE_REQUIRED` and `VALIDATION_ERROR` (bad cursor). The other four lack `UNAUTHENTICATED`, `FORBIDDEN` and `PASSWORD_CHANGE_REQUIRED`. On `development`, `IMPERSONATION_EXPIRED` (401) also applies. **Fix:** share one `_AUTH_ERRORS` tuple across the five routes.
- [ ] **A NUL character in a text field causes an unhandled `DataError` (500)** - reproduced with `PATCH {"school": "a\u0000b"}`. PostgreSQL text cannot store it. The gap is in the shared `StrictRequest`, so other text endpoints are probably affected too (not probed). **Fix:** reject `\x00` in the shared request base so it returns `422`.
- [ ] **An absent `emergency_contact` is stored as JSON `null`, not SQL `NULL`** - `src/models/profiles.py:105` (existing code, first reachable over HTTP here). Reproduced after both create and clear: `emergency_contact IS NULL` is false and `jsonb_typeof` is `'null'`. API output is right, but SQL reports or retention checks using `IS NULL` would be wrong. Erasure on `development` assigns `None` to the same column. **Fix:** `JSONB(none_as_null=True)`.
- [ ] **HTTP-level tests are missing** - `tests/e2e/test_me_players.py`. Not covered: another parent's dependent returns `404` on GET/PATCH/DELETE, unlinked `trainer_ids` returns `404`, anonymous returns `401`, child login gets `403 CHILD_FORBIDDEN` on POST/DELETE, and `409 ACTIVE_COMMITMENTS` on DELETE. The first three behaved correctly in a manual probe, so this is a regression-protection gap. The ownership case matters most. `too_old` also asserts only `error_code`, not the `422` status.
- [ ] **Layering and response nullability** - `player_schemas.py` imports `LinkRow` from the repository layer; import it through the service instead. `PlayerProfileResponse.birth_date`/`gender` are nullable while the spec says non-null; align one with the other.
- [ ] **Smaller leftovers** - `allow_duplicate` has no OpenAPI description. The spec says `Idempotency-Key` is accepted on POST, but P2-D4 ignores it. The `null_required` assertions in the pagination test duplicate the new parametrised test. The pagination test order still depends on the uuid7 tiebreaker.

### Status of earlier Task 14 findings
- Resolved: null guard names the field; all four required fields are tested; `PATCH {}` and clearing nullable fields are tested, including an `emergency_contact` round trip.
- Resolved on `development` (`4f33d81`), not on this branch: `UpdateMe` uses a `field_validator`. Integrating `development` closes it.

### Positive Notes
- Handlers are thin, and every service call passes `principal.user_id`; foreign profiles return `404` on GET, PATCH and DELETE.
- `exclude_unset` with field validators gives correct omitted-versus-null behaviour, now well tested.
- The list route loads links in one batch query, with no N+1.

## Verification Evidence
- Worktree: `uv run ruff check .` passed; `uv run ruff format --check .` 126 files formatted; `uv run mypy src tests` no issues in 122 files; `uv run pytest -q` 239 passed, 1 existing warning.
- Scratch export of `development` with these files and minimal wiring: `pytest` 373 passed, 1 warning. Ruff and mypy were not run on that copy.
- Edge cases above were probed over HTTP against both bases with the same results. Child-login `403` was not probed.
- DoD Minimum "no uncommitted changes" is not met: the work is uncommitted.

---

# Task 14 post-merge review (`a0ca69a`, merge `7e864b2`, branch `feature/epic-01-p2`) — 2026-12-23

Scope: strict `EmergencyContact`, the committed `/me/players` routes, schemas, tests and spec, and the resolution of the `development` (`6c49fa9`) merge.

## Summary
The strict `EmergencyContact` fix is correct and tested on POST and PATCH, and the merge resolution is sound. Both Majors from the third review are closed. Two Majors remain: a NUL character in a text field returns 500 and writes the submitted child and emergency-contact data to the application log, and the R-01 tests that TASK-003 deferred to this change were not added. 0 Critical, 2 Major, 6 Minor.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- [ ] **A NUL character causes a 500 that logs personal data in clear text** - `src/api/v1/common/schemas.py` (`StrictRequest`), `src/db/session.py` (`create_engine`), `src/api/errors.py` (`_handle_unexpected`). Raised from Minor: the earlier review saw the 500 but not the log content. Reproduced with `POST /me/players`, `"school": "a\u0000b"`: the response is a clean 500, but the `request.unhandled_error` line contains the SQL parameters, including the child's name and the emergency contact's name and phone. `redact_pii` works on keys, so it cannot clean a formatted traceback. Any other unhandled SQLAlchemy statement error would log its parameters the same way. **Fix:** (a) `hide_parameters=True` in `create_engine`; (b) reject `\x00` in strings in `StrictRequest`, including nested models, so the client gets 422; (c) test both.
- [ ] **R-01 test obligation for `/me/players` is not met** - `tests/e2e/test_r01_super_admin_forbidden.py` (`_ROLE_GATED_ROUTES`). `specs/architect-architecture.md` (R-01) requires a direct super_admin `403` test for `POST /me/players` and one success through an impersonated token with the audit row. `tasks/TASK-003/writing-plans-plan.md:65` defers these to the plan that adds the routes, which is this one. The list still has only `/me/contexts` and `/trainer/players/{id}`. Behaviour is correct today: a probe got `403 FORBIDDEN` on all five routes, and an impersonated POST got `201`, `X-Impersonated-By` and an `impersonation.request` audit row. **Fix:** add the five routes to `_ROLE_GATED_ROUTES` and one impersonated-parent create test.

### Minor (Consider)
- [ ] **`EmergencyContactOut` is less lenient than its comment says** - `src/api/v1/me/player_schemas.py:20`. `name` and `phone` are required, so a stored row without one raises `ValidationError` and the whole list returns 500 (reproduced by editing a row in SQL). The API cannot write such a row. **Fix:** make both `str | None`, or correct the comment.
- [ ] **Contact content is still weakly checked** - `src/api/v1/me/player_schemas.py:14`. `{"phone": "n/a"}` and a name and phone of only zero-width spaces return 201. Decide whether `phone` needs a minimal format rule, such as at least some digits.
- [ ] **DELETE can return 500 after a successful commit** - `src/services/players.py` (`delete`). It calls `self._cache.invalidate` directly for a dependent with a child login; a Redis failure at that point returns 500 although the dependent is gone (reproduced). Existing service code, now reachable over HTTP. **Fix:** use `invalidate_after_commit`, as erasure does (D-08).
- [ ] **An absent `emergency_contact` is stored as JSON `null`** - `src/models/profiles.py:105`. Still open and reproduced after the merge: `emergency_contact IS NULL` is false. **Fix:** `JSONB(none_as_null=True)`.
- [ ] **The contract is still incomplete** - `specs/api-designer-spec.md` PATCH row lacks `allow_duplicate: bool = false`. The `responses=` lists in `src/api/v1/me/players.py` omit auth errors: `UNAUTHENTICATED`, `FORBIDDEN` and `PASSWORD_CHANGE_REQUIRED` on most routes, and now `IMPERSONATION_EXPIRED` and `AUDIT_UNAVAILABLE`. The list route also omits `VALIDATION_ERROR` (bad cursor). The spec says `Idempotency-Key` is accepted on POST, but the route ignores it.
- [ ] **Smaller leftovers** - `player_schemas.py` imports `LinkRow` from the repository layer. `birth_date` and `gender` are nullable in the response but not in the spec. The `null_required` assertions in the pagination test duplicate the parametrised test.

### Status of the third-review findings
- Closed: stale base (merged, 0 commits behind local `development`), blank or unknown `EmergencyContact` input, missing 404/401/403/409 HTTP tests.

### Positive Notes
- Separate request and response models keep input strict without blocking reads of older blank values.
- The invalid-contact test checks the exact field and that nothing was stored, on both POST and PATCH.
- The merge keeps both sides of `providers.py` and `router.py` and all earlier review findings. The owner lock and trainer `FOR SHARE` check from TASK-003 now protect the new routes.

## Verification Evidence
- On `7e864b2`: `uv run pytest -q` 387 passed, 1 existing warning; `uv run ruff check .` passed; `uv run ruff format --check .` 160 files formatted; `uv run mypy src tests` no issues in 156 files.
- `alembic heads`: single head `0004`. No conflict markers in `src`, `tests`, `specs` or `tasks`.
- Items marked reproduced or probed were run against a scratch export of `7e864b2`; the probe tests are not in the repository.
- Working tree was clean before this file was updated.

---

# Review of `3359a83` (NUL rejection, hidden SQL parameters, R-01 tests, branch `feature/epic-01-p2`) — 2026-12-23

Scope: the commit diff against `7e864b2`: `create_engine`, `StrictRequest`, `NoNulStr`, the two admin query parameters and the new tests.

## Summary
Both Majors from the post-merge review are closed. NUL input now returns 422 on every input tried, and SQL parameters no longer appear in SQLAlchemy errors. One narrower logging gap remains: the driver's own message can still contain row values. No request that triggers it was found. 0 Critical, 0 Major, 4 Minor.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- None.

### Minor (Consider)
- [ ] **Driver messages can still put personal data in the logs** - `src/db/session.py:24`, `src/api/errors.py` (`_handle_unexpected`). `hide_parameters` hides only SQLAlchemy's parameter list. Reproduced at engine level with `create_engine`: a NOT NULL violation on `player_profiles` prints `DETAIL: Failing row contains (...)` with the name and school, and an asyncpg argument type error prints the value. `_handle_unexpected` logs the full traceback, so either would reach the log (SEC-04). Severity is Minor because no HTTP path to such an error was found. **Fix:** in the log processor chain, drop `DETAIL:` lines and asyncpg argument values from formatted database exceptions, or log only the error class, SQLSTATE and constraint name plus stack frames for `DBAPIError`. Until then, the comment on `hide_parameters` should say that it does not cover driver messages.
- [ ] **No test checks the log output** - `tests/unit/test_db_session.py:14`. The test asserts the engine flag, not the outcome. The e2e tests use their own engine from `tests/conftest.py`, which does not set the flag. **Fix:** force a database error through `create_engine` and assert that the formatted exception does not contain a marker value. Add it with the fix above.
- [ ] **The NUL check does not cover strings inside lists or dicts** - `src/api/v1/common/schemas.py:40`. The validator checks a field only when its value is a string. Nested `StrictRequest` models are covered. No request model has a `list[str]` or `dict` field today, so nothing is exposed, but a future one would be missed without notice. **Fix:** use `NoNulStr` as the item type when such a field is added, and say so in the comment.
- [ ] **The rule is not in the API contract** - `specs/api-designer-spec.md`. Add one line to the common conventions: strings that contain U+0000 return `422 VALIDATION_ERROR`.

### Status of earlier findings
- Closed: NUL character causing a 500 with personal data in the log; R-01 tests for `/me/players`.
- Not touched by this commit, still open: all six Minors of the post-merge review (`EmergencyContactOut` strictness, contact content rules, DELETE returning 500 after commit on a Redis failure, JSON `null` for an absent contact, spec and `responses=` gaps, smaller leftovers). They were not re-probed.

### Positive Notes
- The check sits in the shared request base class, so every request body gets it, and the error names the exact field, including nested ones.
- The R-01 cases send valid bodies, so only the role check can reject them. The impersonation test checks the owner, the response header and the exact audit row.

## Verification Evidence
- On `3359a83` with a clean tree: `uv run pytest -q` 400 passed, 1 existing warning; `uv run ruff check .` passed; `uv run ruff format --check .` 161 files formatted; `uv run mypy .` no issues in 157 files; `alembic heads` single head `0004`; 0 commits behind local `development`.
- HTTP probes on a scratch export of the commit, all 422: NUL in a body key, date, UUID list item, login identifier, path id, both cursors and the admin `query`; a lone surrogate in a body value and key.
- Driver message probes ran on PostgreSQL 16 through `create_engine`, not over HTTP. The probe tests are not in the repository.
- DoD Minimum: this file is an uncommitted change after the review.

---

# Review of `c679516` (DB error exposure test, task docs, branch `feature/epic-01-p2`) — 2026-12-23

Scope: the commit diff against `3359a83`: `tests/integration/test_db_error_exposure.py` and the two task docs. No production code changed.

## Summary
The test is sound for what `hide_parameters` covers: it fails when the flag is turned off. The two strict xfail cases record the known driver-message leak, but they do not reliably signal when it is fixed. The fix suggested in the previous review is also incomplete, because the server and the job worker log exceptions outside structlog. 0 Critical, 0 Major, 3 Minor.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- None.

### Minor (Consider)
- [ ] **The strict xfails can stay green after the leak is fixed** - `tests/integration/test_db_error_exposure.py:15-19,67-69`. Two causes, both reproduced:
  - `raises=AssertionError` also accepts a failure of the first assertion (`expected_error in formatted`). With a wrong `expected_error`, both cases still report XFAIL. The same happens with an engine-level redaction that replaces the driver message text.
  - The test formats the raw exception, not the log output. With redaction added to the structlog chain, as the previous review suggested, both cases still report XFAIL.

  So the statement in `verify-report.md` that the xfails "will fail the suite once this is fixed" holds only for a fix that changes the exception and keeps the expected text. **Fix:** identify the error by type or SQLSTATE outside the xfail condition (for example, call `pytest.fail`, which does not raise `AssertionError`, when it is the wrong error), and leave only the marker check as the expected failure. Decide where redaction will live, then assert at that boundary.
- [ ] **The suggested log-processor fix does not cover every log path** - `src/api/errors.py:77`, `src/jobs/worker.py`; corrects the first Minor of the `3359a83` review. Starlette re-raises the exception after `_handle_unexpected` returns, and uvicorn logs it with `exc_info` through standard logging. arq does the same for failed jobs with `logger.exception`. Neither passes through the structlog processors. Reproduced up to the re-raise: the exception that leaves the app still contains the marker value. The uvicorn and arq parts were read in the installed packages, not run. Still Minor, because no HTTP path to such an error is known. **Fix:** redact at the engine (SQLAlchemy `handle_error` event), or use one formatter for both structlog and standard logging. An engine-level fix must keep `constraint_name`, which `translate_integrity_error` reads.
- [ ] **The comment on `hide_parameters` is still incomplete** - `src/db/session.py:24`. It does not say that driver messages are not covered. The previous review asked for this until the leak is fixed. **Fix:** add it to the comment.

### Status of earlier findings
- "No test checks the log output": partly closed. The formatted exception is now tested through `create_engine`; the log output is not.
- Still open: driver messages in logs, NUL check inside lists and dicts, NUL rule missing from the API spec, and the six Minors of the post-merge review. The last eight were not re-probed.

### Positive Notes
- The test uses the real `create_engine` and PostgreSQL, so it checks behavior and not only the engine flag.
- The temporary table is created in a transaction that is never committed, so the shared test database is not changed.
- The known leak is recorded in the suite with a reason, not only in a document.

## Verification Evidence
- On `c679516` with a clean tree: `uv run pytest -q` 401 passed, 2 xfailed, 1 existing warning; `uv run ruff check .` passed; `uv run ruff format --check .` 162 files formatted; `uv run mypy .` no issues in 158 files. 4 commits ahead of local `development`, 0 behind.
- `--runxfail` confirms that both xfail cases currently fail on the marker check, which is the intended reason.
- Probes ran on a scratch export of the commit and are not in the repository: `hide_parameters=False` (bound-parameters case fails, as it should), wrong `expected_error`, structlog-only redaction, engine-level message replacement, and a NOT NULL error raised through the app's exception handlers.
- File naming follows the skill-prefix convention. This file is an uncommitted change after the review.

---

# Review of `757924a` (narrowed DB error xfails, log output assertions, branch `feature/epic-01-p2`) — 2026-12-23

Scope: the commit diff against `c679516`: `tests/integration/test_db_error_exposure.py`, the `c679516` review findings and the verify report. No production code changed.

## Summary
The first Minor of the `c679516` review is fixed: the xfails now accept only the marker check as the expected failure, and they fail the suite when the leak is fixed in the engine or in the structlog chain. One blind spot remains: the server-log cases do not see a fix made in a log formatter. The leak itself is still open. 0 Critical, 0 Major, 1 new Minor.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- None.

### Minor (Consider)
- [ ] **The server-log cases do not detect a formatter-level fix** - `tests/integration/test_db_error_exposure.py:97-101`. `caplog.text` is rendered by pytest's own handler and formatter, not by the ones the application or uvicorn configures. Reproduced: with a redacting formatter installed on the `uvicorn` logger's handler by `configure_logging`, both server-log cases still report XFAIL. The `c679516` review named a shared formatter as one of two possible fixes, so with that choice the markers would stay after the fix. **Fix:** redact in the engine (`handle_error` event), which this test does detect on both paths. If a formatter is chosen instead, make the server-log case read the output of the configured handler and not `caplog.text`.

### Status of earlier findings
- Closed: "The strict xfails can stay green after the leak is fixed" (`c679516`), except for the formatter case above.
- Closed for the app log: "No test checks the log output" (`3359a83`). The server log is imitated, and the arq worker log has no test; `verify-report.md` states both.
- Still open, confirmed: driver messages can put row values in the logs (the four xfails); the comment on `hide_parameters` in `src/db/session.py` does not say that driver messages are not covered.
- Still open, not re-probed: NUL check inside lists and dicts, NUL rule missing from the API spec, and the six Minors of the post-merge review.

### Positive Notes
- A dedicated exception type for the marker check, with the SQLSTATE asserted before it, separates "wrong error" from "known leak".
- The error goes through the real exception handlers and the production structlog processors, so the app-log cases check what is written.
- The fixture restores the structlog configuration and replaces the cached logger, so the result does not depend on test order.

## Verification Evidence
- On `757924a` with a clean tree: `uv run pytest -q` 402 passed, 4 xfailed, 1 existing warning; `uv run ruff check .` passed; `uv run ruff format --check .` 162 files formatted; `uv run mypy .` no issues in 158 files. 5 commits ahead of local `development`, 0 behind.
- Changed copies of the commit, run in a scratch directory and not in the repository:

| Change | Result |
|---|---|
| Redaction in the structlog chain only | 2 app-log cases XPASS (strict failure); 2 server-log cases XFAIL, correct because that path still leaks |
| Redaction in the engine, SQLSTATE kept | all 4 cases XPASS (strict failure) |
| Structlog redaction plus a redacting formatter on the `uvicorn` handler | 2 app-log cases XPASS; 2 server-log cases still XFAIL (the finding above) |
| `hide_parameters=False` | both bound-parameters cases fail on the marker check |
| Wrong expected SQLSTATE | all 6 cases fail, none is hidden by the xfail |

- The probes did not run a real uvicorn process or the arq worker.
- File naming follows the skill-prefix convention. This file is an uncommitted change after the review.

---

# Review of `c064e94` (server-log cases read the uvicorn handler, branch `feature/epic-01-p2`) — 2026-12-23

Scope: the commit diff against `757924a`: `tests/integration/test_db_error_exposure.py`, the `757924a` review findings and the verify report. No production code changed.

## Summary
The Minor of the `757924a` review is fixed: a redacting formatter on the server log now makes both server-log xfails fail the suite. The new fixture has one side effect on pytest's own log handlers, which matters only when pytest writes a log file. The leak itself is still open. 0 Critical, 0 Major, 1 new Minor.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- None.

### Minor (Consider)
- [ ] **The `logs` fixture changes logging state that it does not restore** - `tests/integration/test_db_error_exposure.py:60-81`.
  - `dictConfig` closes every handler that exists in the process, including pytest's log file handler. Reproduced: with `--log-file`, a record logged by a later test is missing from the file. On `757924a` the same record is written. The project does not configure a log file today, so the current runs are not affected.
  - The root logger is not saved. `configure_logging` does not change it under pytest today, because `basicConfig` does nothing when root already has handlers. If it later uses `force=True`, pytest's file handler is removed from root and a handler bound to the test's `StringIO` stays there for the rest of the run (reproduced).

  **Fix:** add the root logger to the saved loggers. For the closed handlers, either run the server-log cases against a uvicorn subprocess, or accept the limit and state it in the fixture comment.

### Status of earlier findings
- Closed: "The server-log cases do not detect a formatter-level fix" (`757924a`).
- Still open, confirmed: driver messages can put row values in the logs (the four xfails); the comment on `hide_parameters` in `src/db/session.py:24` does not say that driver messages are not covered.
- Still open, not re-probed: NUL check inside lists and dicts, NUL rule missing from the API spec, and the six Minors of the post-merge review.

### Positive Notes
- The fixture uses uvicorn's own `LOGGING_CONFIG` in the same order as a real start, and copies it, so the shared dictionary is not changed.
- The output is checked for the log message before the marker check, so an empty capture fails the test and is not hidden by the xfail.

## Verification Evidence
- On `c064e94` with a clean tree: `uv run pytest -q` 402 passed, 4 xfailed, 1 existing warning; `uv run ruff check .` passed; `uv run ruff format --check .` 162 files formatted; `uv run mypy src tests` no issues in 158 files. 6 commits ahead of local `development`, 0 behind.
- Changed copies of the commit, run in a scratch directory and not in the repository:

| Change in `configure_logging` | Result |
|---|---|
| Redacting formatter on the `uvicorn` handler | 2 server-log cases XPASS (strict failure); 2 app-log cases XFAIL, correct because that path still leaks |
| `uvicorn` loggers propagate to a redacting root handler (`force=True`) | 2 server-log cases XPASS (strict failure); 2 app-log cases XFAIL |

- A real uvicorn process with the application's exception handlers and `configure_logging` wrote `ERROR:    Exception in ASGI application` and the exception text to stderr, and the structlog line to stdout. This confirms that the test imitates the server log path correctly. The probe raised a plain `RuntimeError`, not a database error.
- The arq worker log path was not run.
- File naming follows the skill-prefix convention. This file is an uncommitted change after the review.

---

# Review of `ebf1513` (driver messages redacted in database errors, branch `feature/epic-01-p2`) — 2026-12-23

Scope: the commit diff against `c064e94`: `src/db/redaction.py`, `src/db/session.py`, their unit tests, `tests/integration/test_db_error_exposure.py` and the task notes.

## Summary
The leak is fixed at the engine, so the application log and the server log are both covered, and the four former xfails pass as ordinary assertions. No row value appeared in any PostgreSQL or asyncpg error that was probed. Constraint translation, disconnect detection and pre-ping still work. The main cost is that connection errors lose their explanation in the logs. 0 Critical, 0 Major, 3 Minor.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- None.

### Minor (Consider)
- [ ] **Connection errors lose the only text that explains them** - `src/db/redaction.py:41-47`. asyncpg client errors have no SQLSTATE or schema identifiers. Reproduced: after the backend was terminated, the log text is `InternalClientError: driver message redacted`, with nothing about the lost connection. These messages do not quote row values.
  **Fix:** keep the original message when `context.is_disconnect` is true, and for SQLSTATE classes that describe the connection or server state (`08`, `3D`, `53`, `57`). Redact everything else, as now. Add a test for both branches.
- [ ] **Migrations run on an engine without either protection** - `src/db/migrations/env.py:21`. It calls `create_async_engine` directly, so neither `hide_parameters` nor the listener applies. A data migration that fails could print row values to the deployment log. This predates the commit and is noted in the verify report.
  **Fix:** build the engine with `src.db.session.create_engine`. Check that its 5 s connect timeout is acceptable for migrations.
- [ ] **Rewriting `.message` is not tested** - `src/db/redaction.py:55-56`. Removing these two lines leaves all 12 related tests green. The attribute does not appear in a traceback, but an error reporter that reads exception attributes would see it.
  **Fix:** give `_DriverError` in `tests/unit/test_db_redaction.py` a `message` attribute that holds the marker, and assert that it is replaced.

### Status of earlier findings
- Closed: driver messages can put row values in the logs; the comment in `src/db/session.py` now says that `hide_parameters` does not cover the driver's message.
- Still open, code unchanged: the `logs` fixture does not restore all logging state (`c064e94`).
- Still open, not re-probed: NUL check inside lists and dicts, NUL rule missing from the API spec, and the six Minors of the post-merge review.

### Positive Notes
- One listener in `create_engine` covers both the API and the worker, which are its only callers in `src`.
- `constraint_name` is kept both as an attribute and in the message format that the fallback regex in `translate_integrity_error` reads.
- The new `value-in-message` case covers a message that quotes the value itself, not only DETAIL.

## Verification Evidence
- On `ebf1513` with a clean tree: `uv run pytest -q` 410 passed, no xfails, 1 existing warning; `uv run ruff check .` passed; `uv run ruff format --check .` 164 files formatted; `uv run mypy src tests` no issues in 160 files. 7 commits ahead of local `development`, 0 behind.
- Probes through `create_engine` against PostgreSQL 16, checking the full formatted traceback:

| Case | Result |
|---|---|
| Invalid datetime, UUID, surrogate and NUL arguments | No row value |
| Unique violation in `executemany`, and a deferred one at commit | No row value; translated to the correct domain message |
| Backend terminated during a connection | `connection_invalidated` is true; the next connection works |
| Backend terminated while pooled | Pre-ping replaces the connection |

- SQLAlchemy errors raised before the driver is called are left unchanged by design. One probe, a JSONB value that cannot be serialized, printed the dictionary key (not the value). The JSONB columns are typed with string values, so no current path to this was found.
- Mutations in a scratch copy, run against the three related test files:

| Change | Result |
|---|---|
| Listener not registered | 6 failed |
| Deeper causes kept | 1 failed |
| Free-text attributes kept | 3 failed |
| Wrapped error text kept | 5 failed |
| `.message` kept | 12 passed, not detected |

- A real uvicorn process and the arq worker log path were not run.
- File naming follows the skill-prefix convention. This file is an uncommitted change after the review.

---

# Task 15 review: child-trainer links (uncommitted on `b6bae1f`, worktree `epic-01-p2-part2`) — 2026-12-23

Scope: `add_trainer` and `remove_trainer` in `src/services/players.py`, the two `/me/players/{player_id}/trainers` routes, `AddTrainerLinkRequest` and the new tests.

## Summary
The code is correct in every case tried, including concurrent calls and races with trainer deactivation and parent erasure. The one Major is a test gap: the ownership check on both new routes can be removed and the tests for this feature still pass. 0 Critical, 1 Major, 5 Minor.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- [ ] **No test covers another parent's dependent on the new routes** - `src/services/players.py` (`add_trainer`, `remove_trainer`), `tests/e2e/test_me_players.py`. With the ownership check removed from either method in a scratch copy, all 59 tests in the two changed test files still pass. The code is correct today, but a regression would let one parent change the trainers of another parent's child. The requirements ask for one cross-tenant `404` test per tenant-scoped route.
  **Fix:** add an e2e test where a second parent, linked to the same trainer, calls POST and DELETE on the first parent's dependent. Expect `404` and unchanged links. The shared trainer matters: without it, POST returns `404` from the trainer check instead.

### Minor (Consider)
- [ ] **The new routes are missing from the R-01 list** - `tests/e2e/test_r01_super_admin_forbidden.py:30` (`_ROLE_GATED_ROUTES`). The other five `/me/players` routes are there. Both new routes returned `403 FORBIDDEN` when added in a scratch copy.
  **Fix:** add the two entries.
- [ ] **Three behaviours are not protected by tests** - `src/services/players.py`. Each of these changes leaves the 59 tests green: not refreshing `linked_at` on reactivation; calling the cache directly instead of through `invalidate_after_commit`; returning `404` instead of success when a concurrent unlink wins.
  **Fix:** advance the clock and assert `linked_at` after reactivation; make `PrincipalCache.invalidate` raise a `RedisError` and assert success; end the link from `rsvp.on_call`, or with a second session, and assert no error.
- [ ] **Reactivation keeps the old link source** - `src/services/players.py` (`add_trainer`). A link created through a share link and then restored by the parent still has `source = share_link` (reproduced), although `linked_at` is new. The spec does not say which is right.
  **Fix:** decide whether `source` means first or latest origin. If latest, set `source = PARENT` and clear `share_link_id`. Otherwise, add a short comment.
- [ ] **The spec omits two status codes for POST and one for DELETE** - `specs/api-designer-spec.md:618`. The routes also return `403 CHILD_FORBIDDEN` (both) and `422 VALIDATION_ERROR` (POST).
  **Fix:** add them to the status code line.
- [ ] **One parametrised test holds two different setups** - `tests/integration/test_player_service.py` (`test__players__add_trainer_needs_an_active_trainer_linked_to_the_parent`). `status=None` means "active but not linked", and an `if/else` builds each case.
  **Fix:** split it into two tests.

### Status of earlier findings
- Still open, existing code: `delete` calls `self._cache.invalidate` directly, so a Redis failure after the commit returns 500. The new methods already use `invalidate_after_commit`, so `delete` can do the same.

### Positive Notes
- The implementation corrects the plan where merged work changed the rules: it locks the parent, takes the R-02 `FOR SHARE` lock on the trainer, and calls RSVP with no transaction open.
- `remove_trainer` rereads the link under a lock after the RSVP call.
- Unlinking does not require the parent to be still linked to the trainer, or the trainer to be active, so a parent can always clean up.

## Verification Evidence
- Worktree: `uv run pytest -q` 425 passed, 1 existing warning; `uv run ruff check .` passed; `uv run ruff format --check .` 164 files formatted; `uv run mypy src tests` no issues in 160 files.
- Probes in a scratch copy against PostgreSQL 16; the probe tests are not in the repository:

| Case | Result |
|---|---|
| 6 concurrent adds | 1 reported as new, 5 as existing; one active link |
| 6 concurrent removes | No errors; link inactive |
| Trainer deactivated during an add | Deactivation waits; both succeed |
| Parent erased during an add | Erasure waits; link ends inactive |
| Redis failure after commit, add and remove | Both succeed and log a warning |

- Mutations caught by the tests: child check removed (add and remove), parent lock removed, parent-trainer link check removed.
- Not probed: an impersonated call to the new routes.
- Branch is level with local `development`. DoD "no uncommitted changes" is not met: the work is uncommitted.

---

# Task 16 review: child login (uncommitted on `aeea27e`, worktree `epic-01-p2-part3`) — 2026-12-23

Scope: `src/services/child_login.py`, `src/core/synthetic_email.py`, `POST /me/players/{player_id}/login`, the login shutdown in `PlayerService.delete`, `resend_verification`, `UserBrief.email`, the spec change and the new tests.

## Summary
Creation and removal work as specified, including concurrent creates and races with removal and parent erasure. The one Major is that an impersonating admin can set a child's password and keep using that login after the impersonation ends. 0 Critical, 1 Major, 7 Minor.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- [x] **An impersonating admin can create credentials that outlive the impersonation** - `src/api/v1/me/players.py:197` (`create_child_login`), `src/services/child_login.py:99`. Reproduced: an admin impersonating a parent created a child login with a chosen password, exited, and signed in as the child. That session has no `act` claim, so it is not limited to 60 minutes and its requests are not audited as impersonation. The `player.child_login_created` row names only the parent; `act_user_id` and `request_id` are empty. Only the separate `impersonation.request` row shows the admin.
  **Fix:** reject the route when `principal.act` is set (`403 IMPERSONATION_FORBIDDEN`), and add the code to the spec and a test. The spec currently uses that code only for `/admin/*`, so the spec owner should confirm. If support staff must be able to do this, at least pass `act_user_id` and `ctx` to the audit record, as `TrainerPlayersService` does.

### Minor (Consider)
- [ ] **A removed child's username and email stay taken** - `src/services/players.py:251` (`_disable_child_login`). Reproduced: after removing and re-adding a dependent, the same username returns `USERNAME_TAKEN` and the same email returns `EMAIL_TAKEN`. The parent has no way to release them, and the child's real email stays stored until the parent is erased. The spec does not cover this.
  **Fix:** decide the rule. Either release both on removal (`username = None`, a synthetic email), or state in the spec that they stay reserved.
- [ ] **Removal can fail with a deadlock while the child refreshes a session** - `src/services/players.py:255-259`. `delete` locks the user row and then the tokens; `refresh` locks the token and then needs the user row for the insert. Reproduced with a forced pause in `refresh`: PostgreSQL aborts `delete`, the transaction rolls back, and the dependent and its login stay active. The error is not translated, so the client would get a 500; a retry is safe. Admin deactivation already has the same problem, so this is an existing pattern that now also affects `delete`.
  **Fix:** make refresh take the user row lock before the token lock, which fixes both paths. Add a race test.
- [ ] **Open impersonation sessions of the child are not closed** - `src/services/players.py:251`. Admin deactivation and erasure call `close_for_targets`; removal does not. The token is refused while the login is inactive, but the session row stays open. Reproduced: after an admin reactivated the login, the old impersonation token worked again.
  **Fix:** call `close_for_targets([child.id], now, "deactivated")` in the same transaction.
- [ ] **No specific rate limit on the new route** - `src/api/v1/me/players.py:179`. Only the default 300 requests per minute applies. Each call that passes the first checks runs zxcvbn and argon2, and `USERNAME_TAKEN` / `EMAIL_TAKEN` show whether an account exists. 25 calls in a row were all answered with 409.
  **Fix:** add a per-parent `RateRule`, checked before hashing.
- [x] **The new route is missing from the R-01 list** - `tests/e2e/test_r01_super_admin_forbidden.py:30`. It returned `403 FORBIDDEN` for a direct super_admin token in a probe.
  **Fix:** add the entry.
- [x] **Several behaviours are not protected by tests** - `tests/integration/test_child_login.py`, `tests/e2e/test_me_players.py`. The mutation table below lists the changes that leave the 76 related tests green. The most useful to cover: a child calling this route must get `403 CHILD_FORBIDDEN` (FR-036 asks for a 403 test on each blocked endpoint; the current e2e test only calls `POST /me/players`), the password must not be based on the username or child's name, and both audit rows must exist.
  **Fix:** add those three tests, and one race test for the owner and dependent locks.
- [ ] **A child without a real email has no way to recover a password** - `src/services/child_login.py:76`. A synthetic address cannot receive a reset, and a second `POST` returns `INVALID_STATE_TRANSITION`. The parent's only option is to remove and re-add the dependent, which also loses the username. This is a gap in the spec, not a defect in the code.
  **Fix:** record it as an open item, for example a parent-initiated password reset.

### Status of earlier findings
- Closed: a removed dependent's login stayed active with live refresh tokens.
- Closed: `delete` called the cache directly, so a Redis failure after commit returned 500. It now uses `invalidate_after_commit`, though no test covers this.

### Positive Notes
- The implementation improves on the plan: it locks the owner before the dependent, checks that the owner is active, takes the token lifetime from settings, and includes the email in the password policy inputs.
- Policy checks and hashing run outside any transaction, and the state is checked again under locks afterwards.
- Taken usernames and emails rely on the unique constraints, so there is no check-then-insert race.
- `resend_verification` skips synthetic addresses, which the plan did not cover.

## Verification Evidence
- Worktree: `uv run pytest -q` 444 passed, 1 existing warning; `uv run ruff check .` passed; `uv run ruff format --check .` 167 files formatted; `uv run mypy src tests` no issues in 163 files.
- Probes in a scratch copy against PostgreSQL 16; the probe tests are not in the repository:

| Case | Result |
|---|---|
| 5 concurrent creates for one dependent (3 runs) | 1 created, 4 `INVALID_STATE_TRANSITION` |
| Create during removal | Removal wins; create returns `NOT_FOUND`; no user left behind |
| Create during parent erasure | Erasure wins; create returns `NOT_FOUND` |
| Removal during parent erasure (3 runs) | Erasure wins; login erased; no live tokens |
| Refresh paused before its insert, then removal or admin deactivation | Deadlock; the removal or deactivation is rolled back |

- Mutations, run against the three related test files (76 tests):

| Change | Result |
|---|---|
| Owner status check removed | 1 failed |
| Login status not set to inactive | 2 failed |
| Refresh families not revoked | 1 failed |
| Cache not invalidated on removal | 1 failed |
| `forbid_child` removed | not detected |
| Owner, dependent or child row lock removed (each separately) | not detected |
| Password policy inputs dropped | not detected |
| Either audit action renamed (each separately) | not detected |
| Cache called directly on removal | not detected |
| Parent's timezone not copied | not detected |

- DoD "no uncommitted changes" is not met: the work is uncommitted.

---

# Task 16 follow-up review: impersonation block on child login (uncommitted on `aeea27e`) — 2026-12-23

Scope: `forbid_impersonation` in `src/api/deps.py`, its use on `POST /me/players/{player_id}/login`, the spec changes, the R-01 test entries, and the child login tests added after the previous review.

## Summary
The Major from the Task 16 review is fixed: an impersonated token gets `403 IMPERSONATION_FORBIDDEN`, no child login is created, and the attempt is still audited. No new Critical or Major issues. 0 Critical, 0 Major, 3 new Minor; 5 Minor from the previous review stay open.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- None.

### Minor (Consider)
- [ ] **The impersonation check exists twice** - `src/api/deps.py:165` (`forbid_impersonation`) and `:173` (`require_admin`). Same condition, code and message.
  **Fix:** let `require_admin` depend on `forbid_impersonation`. FastAPI resolves it before the role check in the body, so the order stays the same.
- [ ] **The API spec still lists the route as undelivered P4 work** - `specs/api-designer-spec.md:1013` (endpoint index) and `:1021` (open item "Kept in P4; revisit when planning P2"). It was built in P2 (plan decision P2-D7).
  **Fix:** move the index row to P2 and close the open item.
- [ ] **Two behaviours still have no test** - `src/services/child_login.py` (`timezone=owner_profile.timezone`) and `src/services/players.py` (`invalidate_after_commit` in `delete`). Replacing either leaves the 67 related tests green.
  **Fix:** assert the child's timezone against a parent with a non-default one, and that `delete` succeeds when Redis fails after commit.

### To confirm
- R-01 in `specs/architect-architecture.md` now has an exception: support staff cannot create a child login for a parent at all. The previous review asked the spec owner to confirm this; no confirmation is recorded in the task docs or specs.

### Status of the previous Task 16 findings
- Closed: impersonating admin could create lasting credentials (Major); route missing from the R-01 list; untested behaviours, except the two listed above.
- Open (Minor): removed child's username and email stay taken; possible deadlock between removal and refresh; child impersonation sessions not closed on removal; no specific rate limit on the route; no password recovery for a child without a real email.

### Positive Notes
- The check runs before the service, so a blocked call does no hashing and reveals nothing about the dependent or username.
- The new test asserts the stored state and the audit row, not only the status code.
- The lock tests use real committed transactions, and each fails when its lock is removed.

## Verification Evidence
- Worktree: `uv run pytest -q` 455 passed, 1 existing warning; `ruff check .` passed; `ruff format --check .` 168 files formatted; `mypy .` no issues in 164 files.
- Probes in a scratch copy (not in the repository): impersonated parent and trainer, with the original and a refreshed token, with a valid and an empty body, all got `403 IMPERSONATION_FORBIDDEN` with `X-Impersonated-By`. No token: `401 UNAUTHENTICATED`.
- Mutations, run against the four related test files (67 tests):

| Change | Result |
|---|---|
| `forbid_impersonation` removed from the route | 1 failed |
| super_admin allowed on the `/me/players` routes | 8 failed |
| `forbid_child` removed | 1 failed |
| Owner, dependent or child row lock removed (each separately) | 1 failed each |
| Password policy inputs dropped | 3 failed |
| Either audit action renamed (each separately) | 1 failed each |
| Parent's timezone not copied | not detected |
| Cache called directly on removal | not detected |

- DoD "no uncommitted changes" is not met: the work is uncommitted, including 4 untracked files.

---

# Tasks 17-18 review: availability (uncommitted on `4278e55`, worktree `epic-01-p2-part4`) — 2026-12-23

Scope: `src/core/availability.py`, the availability and coach repositories, `AvailabilityService`, the `/me` and trainer routes, router-level guards on `/trainer`, deletion of availability rows on erasure, and the new tests.

## Summary
No defect was found in access control, tenant isolation, locking or erasure. 0 Critical, 1 Major, 5 Minor. The Major is a test gap: several privacy rules in this change can be broken without any test failing.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- [ ] **Privacy rules are implemented but not protected by tests** - `tests/integration/test_availability_service.py:85` and `:154`. Each of these changes leaves the 57 related tests green:
  - A trainer whose link has ended can still read the player's week (`LinkStatus.ACTIVE` filter removed from `get_linked_player`, `src/repositories/players.py:65`). The test name says "only actively linked", but it covers only a trainer who was never linked. This route is the only caller of the method.
  - Erasing one user deletes every player's availability (`profile_ids` filter removed, `src/repositories/erasure.py:53`). The test asserts that 0 rows remain, and no other person's row exists.
  - Erasing a parent keeps the dependents' weeks (`src/services/erasure.py:116`).
  **Fix:** add an inactive-link case that expects `NOT_FOUND`. In the erasure test, add a dependent's week and an unrelated player's week, then assert that only the unrelated row remains.

### Minor (Consider)
- [ ] **Locks and three other behaviours have no test** - `src/repositories/availability.py:33`, `src/services/availability.py:102`. Not detected: advisory lock removed; caller row lock replaced by a plain read; caller check removed from `replace_dependent`; owner timezone replaced by UTC in the trainer view; `max_length=70` removed. Without the advisory lock, simultaneous parent and child PUTs returned false `422 OVERLAPPING_WINDOWS` in 3 of 3 probe runs.
  **Fix:** add lock tests in the style of `tests/integration/test_child_login_races.py`, plus one assertion for each of the others.
- [ ] **Availability until midnight cannot be expressed** - `src/api/v1/common/availability.py:26`, `src/core/availability.py:19`. An `end_time` of `00:00` or `24:00` returns 422, and `check_conflict` raises `ValueError` for a 23:00-00:00 slot. With a window ending at 23:59, the last minute always conflicts. The spec does not mention this.
  **Fix:** agree the rule with the Epic-02 owner, then document it, including slots that cross midnight.
- [ ] **Times finer than a minute are accepted** - `src/api/v1/common/availability.py:14`. The spec convention is `HH:MM`, but `09:00:00.5` is stored and returned as `09:00:00.500000`.
  **Fix:** reject non-zero seconds and microseconds. Either return `HH:MM` or correct the spec, since responses use `HH:MM:SS`.
- [ ] **OpenAPI errors are inaccurate** - `src/api/v1/me/availability.py:23`, `src/api/v1/trainer/routes.py:70`. Both `/me` GET routes list `OVERLAPPING_WINDOWS`, which they cannot return. The trainer GET routes omit `CONTEXT_NOT_LINKED` and `VALIDATION_ERROR`, so their 422 is documented as FastAPI's `HTTPValidationError` instead of the real `ErrorResponse`.
  **Fix:** use separate read and write lists on `/me`, and add the two codes to `_READ_ERRORS`.
- [ ] **R-01 test list and specs are not updated** - `tests/e2e/test_r01_super_admin_forbidden.py:35`, `specs/api-designer-spec.md:483`. The six new role-gated operations are missing from the super_admin 403 list. The spec does not record the 404 on `/me/availability` (no own player profile), the use of the owner's timezone for a child, or the deletion of availability on erasure.
  **Fix:** add the routes to the list and the three rules to the specs.

### To confirm
- Decision P2-D1 (a slot not fully covered by available windows is a conflict, so an empty week always conflicts) is marked "Confirm with the Epic-02 owner" in the plan. No confirmation is recorded.

### Positive Notes
- Tenant scope comes only from the token, and both trainer lookups filter by trainer in SQL. Foreign ids return 404.
- Writes take the caller's row lock, the same one erasure takes, and then a per-subject lock. The order is consistent with erasure, so no deadlock path was found.
- Two gaps in the plan were closed: times with a UTC offset are rejected, and a former trainer cannot read a deactivated coach's week.
- `check_conflict` and `has_overlap` are pure functions with tests at the minute boundaries.

## Verification Evidence
- Worktree: `uv run pytest -q` 487 passed, 1 existing warning; `ruff check .` passed; `ruff format --check src tests` 173 files formatted; `mypy src tests` no issues in 173 files.
- Probes in a scratch copy (not in the repository), on committed transactions: 16 parallel parent and child PUTs all succeeded; erasing the parent alongside three child PUTs left only an unrelated player's row.
- The erasure probe also passed with the caller row lock removed, so it does not prove that lock is needed; that rests on reading the code.
- Mutations, run against 8 related test files (57 tests):

| Change | Result |
|---|---|
| Caller check removed from `replace_own` | 1 failed |
| Coach `is_active` filter removed | 1 failed |
| Coach trainer filter removed | 2 failed |
| Child's own timezone used | 1 failed |
| Router-level trainer guards removed | 1 failed |
| Inactive links visible to the trainer | not detected |
| Erasure deletes all players' windows | not detected |
| Erasure skips dependents | not detected |
| Advisory lock removed | not detected |
| Caller row lock replaced by a plain read | not detected |
| Caller check removed from `replace_dependent` | not detected |
| Trainer view reports UTC | not detected |
| `max_length=70` removed | not detected |
| Service overlap check removed | not detected (the database constraint returns the same error code) |

- DoD "no uncommitted changes" is not met: the work is uncommitted, including 9 untracked files.

---

# Task 19 review: share links and public preview (uncommitted on `a65a8a9`, worktree `epic-01-p2-part5`) — 2026-12-23

## Summary
The change matches the merged schema and the API spec. Tenant scoping, the R-02 trainer lock and the single `404 SHARE_LINK_INVALID` answer work as specified. No critical or major issues; 5 minor. Most are missing tests and documentation that is out of step with the code.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- None.

### Minor (Consider)
- [ ] **Role guard on GET and DELETE has no test** - `tests/e2e/test_r01_super_admin_forbidden.py:35`, `src/api/v1/trainer/routes.py:27`. Only POST checks the role itself; GET and DELETE rely on the router-level guard. With that guard removed, the 30 related tests still pass. A coach token also carries a trainer scope, so losing the guard would let coaches list and revoke links.
  **Fix:** add the three share-link routes to `_ROLE_GATED_ROUTES`, plus a coach-token 403 test for GET and DELETE.
- [ ] **Four other behaviours have no test** - `src/api/v1/public/routes.py:14`, `src/services/share_links.py:60,119,127`. Not detected: public rate limit removed; `ua_hash` not recorded; `logo_url` always null. By reading, no test runs link creation against a concurrent erasure either; a probe showed that creation does wait for the trainer row lock.
  **Fix:** add a 429 test, assert `ua_hash`, test a trainer with a `logo_key`, and add a creation case to `tests/integration/test_erasure_race.py`.
- [ ] **Redundant query on create** - `src/services/share_links.py:78`, `src/repositories/share_links.py:36`. The flush already loads the server defaults, as its docstring says. All 20 share-link tests pass with `refresh` turned into a no-op.
  **Fix:** delete the `refresh` call and the repository method.
- [ ] **OpenAPI errors are incomplete** - `src/api/v1/trainer/share_links.py:59,83`, `src/api/v1/public/routes.py:22`. DELETE and the public preview document 422 as FastAPI's `HTTPValidationError`. DELETE really returns `ErrorResponse` for a malformed id; the preview has no 422 case. No trainer route lists `CONTEXT_NOT_LINKED`.
  **Fix:** add `VALIDATION_ERROR` to DELETE and `CONTEXT_NOT_LINKED` to the three trainer routes. Remove or override the preview's 422.
- [ ] **Spec and plan do not match the code** - `specs/api-designer-spec.md:683,812`, `tasks/TASK-001/writing-plans-plan-p2.md:5090`. The spec has `target_email: EmailStr | None` (the code correctly uses `str`), and omits the POST 404 and the 404 for an inactive trainer's link. Plan Task 19 still describes hashed tokens, `revoked_at` and `valid=false`. Task 21 depends on `claim_use` and a `FOR UPDATE` lookup, which this change does not provide.
  **Fix:** correct the three spec points, and note in the plan what Task 21 must now add: the locked lookup and the conditional increment.

### To confirm
- A trainer can create any number of `player_static` links; the plan returned the existing one. The spec does not decide this. Each active link also blocks trainer erasure until it is revoked.
- Every successful preview inserts a `share_link_events` row with `ip_hash` and `ua_hash`, up to 300 per minute per IP. I found no retention rule for this table in the specs. Confirm one with the DPO.
- `409 COACH_ALREADY_ASSIGNED` tells any trainer that an email belongs to an active coach on the platform. The spec requires this response; confirm that the disclosure is accepted.

### Positive Notes
- Preview and trainer erasure share `redeemable_share_link_clause`, so the two rules cannot drift apart.
- Creation takes the R-02 lock before any other check, in the same transaction as the insert.
- Codes that cannot exist, including ones with NUL characters, are rejected before the database is queried.
- The list keeps working after GDPR erasure replaces a target email, and a test covers it.

## Verification Evidence
- Worktree: `uv run pytest -q` 511 passed, 1 existing warning; `ruff check .` passed; `ruff format --check .` 187 files formatted; `mypy src tests` no issues in 183 files.
- Coverage from the two new test files: 100% of lines in the new modules.
- Mutations in a scratch copy, run against 4 related test files (30 tests):

| Change | Result |
|---|---|
| `FOR SHARE` removed from the trainer lock | 1 failed (existing player-link race test) |
| Trainer status filter removed from preview | 1 failed |
| Coach `is_active` filter removed | 1 failed |
| Tenant filter removed from list | 1 failed |
| Tenant filter removed from delete | 1 failed |
| Code shape check removed | 1 failed |
| `kind` filter removed | 1 failed |
| `is_active` filter removed | 1 failed |
| Router-level trainer guards removed | not detected |
| Public rate limit removed | not detected |
| `ua_hash` not recorded | not detected |
| `logo_url` always null | not detected |

- DoD "no uncommitted changes" is not met: 5 modified files and the new share-link files are uncommitted.

# Task 20 review: coaches (uncommitted on `2cd937f`, worktree `epic-01-p2-part6`) — 2026-12-23

## Summary
The change follows the API spec and the merged schema. Tenant scoping, public visibility rules, the deactivation row lock and the audit write in the same transaction are correct. No critical or major issues; 4 minor. The main gap is behaviour that works but has no test.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- None.

### Minor (Consider)
- [ ] **Responses validate stored certifications with the strict request model** - `src/api/v1/common/coaches.py:8`, `src/api/v1/me/coach_schemas.py:17`, `src/api/v1/public/schemas.py:24`. `Certification` forbids extra keys and enforces length and year limits, also when reading. A probe with an extra key in the stored JSONB made the unauthenticated `GET /public/coaches/{id}` raise an unhandled `ValidationError` (a 500). The current API cannot write such a row; a later rule change, import or manual fix can. `EmergencyContactOut` in `me/player_schemas.py` is lenient for this reason.
  **Fix:** keep `Certification` for the PATCH body and add a lenient `CertificationOut(BaseModel)` for both responses.
- [ ] **Five behaviours have no test** - `src/services/coaches.py:50,51,53`, `src/api/v1/trainer/coaches.py:42,66`. The related tests still pass when each of these is removed: the user row lock in `update_own`, its account status check, its coach row lock, the `is_active` query parameter in the route, and `act`/`ctx` passed from the deactivate route. The user lock stops profile text from being written back after GDPR erasure. `act` records which admin acted while impersonating a trainer.
  **Fix:** add an erasure race case for `update_own` and an inactive-user case; an e2e `?is_active=false` request; and an impersonated deactivation that asserts `act_user_id`, `request_id` and `ip_hash` on the `coach.deactivated` row.
- [ ] **OpenAPI errors are incomplete** - `src/api/v1/trainer/coaches.py:35,51`, `src/api/v1/public/routes.py:39`. Deactivate and the public profile document 422 as FastAPI's `HTTPValidationError`, but a malformed id returns `ErrorResponse`. The two trainer routes do not list `CONTEXT_NOT_LINKED`. The Task 19 review reported the same gap for share links, and it is still open there.
  **Fix:** add `VALIDATION_ERROR` to both routes and `CONTEXT_NOT_LINKED` to both trainer routes; fix the share-link routes in the same pass.
- [ ] **Plan and spec do not match the code** - `tasks/TASK-001/writing-plans-plan-p2.md:5577`, `specs/api-designer-spec.md:841`. Plan Task 20 still describes `specialties`, `GET /coaches/{id}`, an idempotent 204 deactivate and `FORBIDDEN` for an inactive coach. The code correctly follows the spec instead. The spec for the public profile omits the 429 and the rule that a non-active coach or trainer account also gives 404.
  **Fix:** mark plan Task 20 as superseded by the spec, and add the two points to the spec.

### Positive Notes
- The public query checks the status of both the coach and the trainer account, which is stricter than the spec and safer.
- `lock_for_trainer` puts tenant scope and the row lock in one query, so another tenant's coach cannot be told apart from a missing one.
- A Redis failure after commit does not turn a successful deactivation into a 500.
- The new role-gated routes were added to the super-admin 403 test, and coach tokens are tested against the trainer routes.

## Verification Evidence
- Worktree: `uv run pytest -q` 550 passed, 1 existing warning; `ruff check .` passed; `ruff format --check .` 195 files formatted; `mypy src tests` no issues in 191 files.
- Mutations in a scratch copy, run against 4 related test files (56 tests):

| Change | Result |
|---|---|
| Deactivate row lock removed | 1 failed |
| Cache invalidation removed | 1 failed |
| Roster tenant filter removed | 2 failed |
| Public `is_active` filter removed | 1 failed |
| Public coach status filter removed | 1 failed |
| Public trainer status filter removed | 1 failed |
| Router-level trainer guards removed | 5 failed |
| Public rate limit removed | 1 failed |
| `update_own` user lock removed | not detected |
| `update_own` status check removed | not detected |
| `update_own` coach row lock removed | not detected |
| Route ignores `is_active` | not detected |
| Route does not pass `act` | not detected |
| Route does not pass `ctx` | not detected |

- DoD "no uncommitted changes" is not met: 8 modified and 8 new files are uncommitted, plus this review.

---

# Task 21 review: registration and share-link redemption (uncommitted on `a540fe4`, worktree `epic-01-p2-part7`) — 2026-12-23

## Summary
The endpoint follows the spec, FR-030 and decisions P2-D13..D19. The single 404 for unusable codes, the atomic use count, the 401 for bad credentials and the 10/min limit work. No critical issues; 1 major, 5 minor. The major issue is missing tests: several access checks and the cache invalidation can be removed with the full suite still green.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- [ ] **Access checks and side effects have no test** - each item below was removed in turn and all 601 tests still passed. The code is correct today; a regression would go unnoticed.
  - Signed-in coach's email against `target_email` - `src/services/registration.py:145`. Without it, any verified coach holding the code can use another person's invitation.
  - Forced password change gate - `src/api/deps.py:163`.
  - Caller's `ACTIVE` status check - `src/services/registration.py:124`.
  - `act_user_id` in the audit row, in both the service and the route - `src/services/registration.py:315`, `src/api/v1/auth/routes.py:117`. P2-D17 allows impersonated redemption on the condition that this is recorded.
  - Cache invalidation for the caller and for a dependent's child login - `src/services/registration.py:138,154`.
  - `send_welcome_email` in `WorkerSettings.functions` - `src/jobs/worker.py:47`. Without it the job is queued and never runs.
  - Email target checked before the account lookup (the account-oracle rule) - `src/services/registration.py:167`.
  - Coach sending `player_profile_ids`, the 100-character name cut, and `last_login_at` - `src/services/registration.py:141,246,182`.

  **Fix:** add a test for each. For the worker, assert that every `JobName` that is queued has a registered function.

### Minor (Consider)
- [ ] **Two trainers can deadlock and get a 500** - `src/services/registration.py:123,133,148`. The role is checked only after the locks. A trainer who redeems a link holds `FOR UPDATE` on their own row and then waits for `FOR SHARE` on the other trainer's row. Reproduced with two trainers redeeming each other's links and the lock step synchronised: one got `WRONG_LINK_KIND`, the other an unhandled `OperationalError: deadlock detected`. It needs exact timing, so it is unlikely in practice.
  **Fix:** refuse roles other than player and coach with `WRONG_LINK_KIND` before `_lock_link`.
- [ ] **An unknown code still costs a password hash** - `src/services/registration.py:97`. A well-formed but unknown code runs zxcvbn and Argon2 before the 404 (probe: one `hash` call). The 10/min limit bounds this per IP only. The test comment "refused cheaply" at `tests/e2e/test_register.py` is wrong for the anonymous case.
  **Fix:** check `find_trainer_id` in a short transaction before hashing, and keep the locked check as it is.
- [ ] **`redeem` is not idempotent for coaches** - `src/services/registration.py:119`. The docstring says a repeat changes nothing. For a coach link the first call uses it up, so a retry after a lost response returns `404 SHARE_LINK_INVALID` (probe). The spec does not describe this.
  **Fix:** return `already_linked=true` when the caller is already an active coach of the link's trainer, or limit the docstring to player links and record the 404 in the spec.
- [ ] **OpenAPI shows the wrong 201 body** - `src/api/v1/auth/routes.py:71`. The 201 schema is `AuthResponse | RegistrationResult`, but 201 always returns `AuthResponse`. Generated clients get a needless union.
  **Fix:** set `responses[201]` to `AuthResponse` and check the generated schema.
- [ ] **The spec's status list is incomplete** - `specs/api-designer-spec.md:360`. It omits 401, `PASSWORD_CHANGE_REQUIRED` and `WEAK_PASSWORD`. It also does not say that the parent's own profile is always linked (P2-D15) or that redemption under impersonation is allowed (P2-D17).
  **Fix:** add these points.

### To confirm
- The 10/min limit is per IP and also covers signed-in calls. A group signing up on one shared network (a club or school Wi-Fi) shares those 10 calls. P2-D18 does not mention this case.
- A player whom the trainer removed can rejoin with the same static link, because redemption reactivates the ended link. The plan's code does this on purpose, but no decision records it.

### Positive Notes
- The lock order matches the plan and the erasure flow, and redemption uses the same `redeemable_share_link_clause` as preview and erasure.
- A bad `Authorization` header gives 401 and never falls back to an anonymous signup.
- Coach accounts stay unverified (P2-D19), so holding a code is not treated as proof of mailbox ownership.
- The welcome job carries only a user id and reads the address when it sends.

## Verification Evidence
- Worktree: `uv run pytest -q` 601 passed, 1 existing warning; `ruff check .` passed; `ruff format --check .` 198 files formatted; `mypy src tests` no issues in 194 files.
- The race tests drafted in the plan for Task 22 were run in a scratch copy: 6 passed. They are not in the repository yet. They catch removal of the link row lock, but not removal of the caller row lock.
- Mutations in a scratch copy, each run against the full suite (601 tests):

| Change | Result |
|---|---|
| Register limit replaced by the default IP limit | 2 failed |
| Trainer lock result ignored | 1 failed |
| Own profile not created on redeem | 1 failed |
| `EMAIL_TAKEN` not mapped to `ACCOUNT_EXISTS` | 1 failed |
| Email job never gives up | 1 failed |
| `FOR UPDATE` removed from `lock_redeemable` | not detected (Task 22 test catches it) |
| Caller row lock replaced by a plain read | not detected (nor by the Task 22 tests) |
| `claim_use` result ignored | not detected (second guard behind the row lock) |
| Caller `ACTIVE` check removed | not detected |
| All cache invalidation removed | not detected |
| Child login cache not invalidated | not detected |
| `act_user_id` not recorded by the service | not detected |
| `act` not passed by the route | not detected |
| Target email check removed from `redeem` | not detected |
| Coach may send `player_profile_ids` | not detected |
| Password-change gate skipped | not detected |
| Welcome job not registered in the worker | not detected |
| Display name not cut to 100 characters | not detected |
| Target email checked after the account lookup | not detected |
| `last_login_at` not set | not detected |

- DoD "no uncommitted changes" is not met: 15 modified and 3 new files are uncommitted, plus this review.

---

# Task 22 review: redemption races and the trainer redeem deadlock (uncommitted on `b235583`, worktree `epic-01-p2-part8`) — 2026-12-24

## Summary
The deadlock fix is correct: a trainer is refused before the link lock, so they never hold their own row while waiting for another trainer's. The new tests fail when the code they protect is broken, with one exception. No critical issues; 1 major (a missing test, not a defect), 3 minor.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- [ ] **No test protects the caller row lock in `redeem`** - `src/services/registration.py:124`. With `get_for_update` replaced by `get_by_id` there, all 620 project tests still pass. `repeated_redeem_by_one_player_counts_once` (`tests/integration/test_registration_races.py:77`) does not cover it, because calls on one link are already serialised by the link row lock. The lock matters when one player without an own profile redeems two trainers' links at once. Probe, 15 rounds: with the lock all 30 calls succeed; without it 15 of 30 fail with an unhandled `IntegrityError` (a 500).
  **Fix:** add a race test where one player without an own profile redeems links of two trainers in parallel. Assert both succeed and one own profile exists. One round may pass by luck, so repeat it, or hold the caller row in another transaction and assert that `redeem` waits.

### Minor (Consider)
- [ ] **The refusal order changed and is not documented** - `src/services/registration.py:135`, `specs/api-designer-spec.md:84`. A trainer or admin role with an unknown or expired code now gets `409 WRONG_LINK_KIND`; before it was `404 SHARE_LINK_INVALID`. This is reasonable and reveals nothing about the code. The spec still describes the error only as "coach_unique used by a non-coach", which also omits a coach using a player link.
  **Fix:** update the spec row, and add a test for a trainer with an unknown code.
- [ ] **The same-email race test checks only the returned codes** - `tests/integration/test_registration_races.py:64`. It would not notice a losing call that left a link or a use count behind. It also does not reach the `uq_users_email` conflict: all calls share one link, so its lock serialises them. That conflict is covered by `test__registration__lost_email_race_is_account_exists`.
  **Fix:** also assert a use count of 1 and one `TrainerPlayerLink`. To exercise the real conflict, use links of two trainers.
- [ ] **The deadlock test comment can mislead** - `tests/integration/test_registration_races.py:135`. The test does not create a deadlock; it proves that the caller does not wait for the trainer row. That is a sound, deterministic check, but the comment reads as if two trainers were racing.
  **Fix:** say that the test checks the absence of the wait which makes the deadlock possible.

### Still open from the Task 21 review
Seen again while reading this code; not part of this change:
- An unknown code still costs a password hash - `src/services/registration.py:97`.
- The `redeem` docstring still promises idempotency that coach links do not have - `src/services/registration.py:120`.
- The 201 response is still documented as a union - `src/api/v1/auth/routes.py:71`.

### Positive Notes
- The role check sits after the status, child and verification checks, so their error precedence is unchanged.
- The `case _` branch stays, so a player or coach with the wrong link kind is still refused.
- The deactivation race tests check both that the call waits and that it then fails.
- Each caller has its own session and queue, and parallelism stays below the pool limit.

## Verification Evidence
- Worktree: `uv run pytest -q` 620 passed, 1 existing warning; `ruff check .` passed; `ruff format --check .` 200 files formatted; `mypy src tests` no issues in 196 files.
- Race file run 5 more times: 7 passed each time, 7.2-7.8 s.
- Mutations in a scratch copy. "Two files" means the race and registration service tests:

| Change | Run against | Result |
|---|---|---|
| Early role check removed | two files | 1 failed: trainer redeem test (timeout) |
| Target email checked after the account lookup | two files | 1 failed: new ordering test |
| `FOR SHARE` on the trainer removed | two files | 1 failed: deactivation test, trainer case |
| `FOR UPDATE` removed from `lock_redeemable` | two files | 1 failed: single-use link test |
| Target email check removed from `redeem` | full suite | 1 failed: existing service test |
| `EMAIL_TAKEN` not mapped to `ACCOUNT_EXISTS` | full suite | 1 failed: existing service test |
| Caller row lock removed from `redeem` | full suite | not detected |

- DoD "no uncommitted changes" is not met: 2 modified files and 1 new file are uncommitted, plus this review.

---

# Task 23 review: email change and the user-then-token lock order (uncommitted on `e5ff162`, worktree `epic-01-p2-part9`) — 2026-12-24

## Summary
No defect was found in the request and confirm logic, and it matches the spec and decisions P2-D20..D23. The new lock order holds for password reset, email verification and email change, but `setup` still uses the old order. No critical issues; 1 major (missing tests for security rules, not a defect), 5 minor.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- [ ] **Security rules of the flow have no test** - `src/services/auth.py:179`, `src/services/email_change.py:59,65,72,74,99`. Each rule below was removed in turn and all 640 tests still passed:
  - a password reset cancels a pending email change. This one matters most: without it, someone who knew the old password can still confirm their address after the owner resets the password, and so take the account;
  - a deactivated user cannot confirm, and cannot request;
  - wrong passwords count toward the login limit, and an exhausted limit blocks the request;
  - a password changed during verification rejects the request.
  **Fix:** add one test per rule. Start with the password reset case, modelled on `test__email_change__password_change_cancels_the_pending_change`.

### Minor (Consider)
- [ ] **`setup` still locks the token before the user** - `src/services/auth.py:211-214`. `resend_invite` locks the user and then supersedes the setup token (`src/services/admin.py:182,189`). Reproduced with a forced pause: PostgreSQL aborts `setup` with `deadlock detected`, an untranslated `OperationalError`, so the client would get a 500. The window is small and the pattern is older than this change, but it is the one token flow left out.
  **Fix:** let `_consume_locking_owner` accept the allowed statuses (`PENDING`, `ACTIVE` for setup), use it in `setup`, and add `setup` to the lock-order test.
- [ ] **Confirm can deadlock with a session refresh** - `src/services/email_change.py:98,109`, `src/services/sessions.py:139,157`. Refresh locks its token and then needs the user row for the insert; confirm does the reverse. Reproduced with a forced pause: the refresh was aborted. This is the known open pattern (TASK-003 m1, child removal), now with one more path.
  **Fix:** lock the user first in refresh, or retry once on SQLSTATE `40P01`. A separate change is reasonable.
- [ ] **The new address stays stored after it is needed** - `src/repositories/one_time_tokens.py:29,59`. Consume and supersede clear `delivery_ciphertext` but not `payload`. Mistyped or abandoned addresses, which may belong to other people, stay until the account is erased.
  **Fix:** clear `payload` on supersede. On consume, clear it after `confirm` has read it. Expired rows need a cleanup job or a stated retention rule.
- [ ] **The lock-and-consume sequence exists twice** - `src/services/email_change.py:96-103`, `src/services/auth.py:347`. The docstring of `_consume_locking_owner` says it is "shared with email change", but `confirm` has its own copy.
  **Fix:** move it to one collaborator that returns the user and the token, or correct the docstring.
- [ ] **Smaller gaps in tests and documents**
  - Also not detected when removed: the verified flag and cache invalidation on confirm, superseding of verification links, both audit records, the forced-password-change gate, the IP limit on confirm, and the address re-check in `request_password_reset`.
  - `tasks/TASK-001/writing-plans-plan-p2.md:8662` still lists a deadlock between a new reset/verify request and confirm. This change removes it.
  - `specs/api-designer-spec.md:422-431` lacks the 403 codes, the limit of 3 per hour and the revocation rules. Task 26 does not list these corrections.

### To confirm
- The old address gets no notice of the change (already open item 9 in the plan). Recommended before production: it is the owner's only signal if someone else changes the address.

### Positive Notes
- A taken address looks the same as a free one at request time; the conflict appears only to the holder of the mailed token.
- Password verification runs outside the transaction, and the hash is compared again under the row lock.
- The job reads the address from the row, so no address or token enters Redis.
- The lock-order tests check the held locks directly instead of hoping for a race.

## Verification Evidence
- Worktree: `uv run pytest -q` 640 passed, 1 warning; `ruff check .` passed; `ruff format --check .` 204 files formatted; `mypy src tests` no issues in 200 files. Coverage of `email_change.py` is 96% (lines 73, 75 and 103 not run).
- Lock-order test file run 3 more times: 5 passed each time.
- Two deadlock probes and 16 mutations ran in a scratch copy, each mutation against the full suite. Detected (3): session revocation removed, worker registration removed, impersonation guard removed. Not detected (13): the rules listed under Major and in the last Minor item.
- DoD "no uncommitted changes" is not met: 13 modified and 4 new files are uncommitted, plus this review.

---

# Task 24 review: avatar upload and `avatar_url` (uncommitted on `63fe053`, worktree `epic-01-p2-part10`) — 2026-12-24

## Summary
The change follows the Task 24 plan and the layering, and all gates pass. Two defects were reproduced: an overlapping confirm can delete the live avatar, and a failing object store returns 500 instead of the documented 502. Both come from the plan's own code. The real storage adapter does not exist yet, so neither can occur in production today. No critical issues; 2 major, 3 minor.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- [ ] **An overlapping confirm can restore a deleted avatar and delete the live one** - `src/services/avatars.py:53-69`. The object is checked before the lock, and the locked block does not check that the profile is unchanged. Reproduced: a confirm of K1 is waiting in `scan`; a second confirm of K1 succeeds; a confirm of K2 succeeds and deletes K1; the first confirm then resumes, saves K1 and deletes K2. The profile points to a missing object and both files are gone.
  There is also a security side. K1 no longer exists, so the "no overwrite" rule on the port does not stop its presigned URL (valid for 10 minutes) from being used again. Content that was never checked or scanned would then be served as the avatar. This follows from the code and the port contract; it was not run against a real store.
  **Fix:** copy `current.avatar_key` to a local variable before the storage calls (the locked re-read refreshes the same ORM object). Under the lock, return the profile if the key is already `object_key`; if it differs from the copy, raise a 409, for example `INVALID_STATE_TRANSITION`. Tried in a scratch copy: the stale confirm is refused and the 22 existing avatar tests pass. The 409 must be added to the route and the spec.
- [ ] **Storage failures return 500 instead of 502** - `src/services/avatars.py:36,53,56`. `ObjectStorageError` is new in this change, but only `_discard` catches it. Raised from `presign_upload`, `describe` or `scan`, it reaches the client as `500 INTERNAL_ERROR` (reproduced for all three). The contract is `502 NOT_AVAILABLE`, and the port says a retry may succeed.
  **Fix:** translate it to `DomainError(ErrorCode.NOT_AVAILABLE, ...) from exc` around these calls, with one test per call. Also set a time limit, as `CommitmentGuard` does for the booking service, or state on the port that the adapter must.

### Minor (Consider)
- [ ] **Behaviour without a test** - each item was removed in turn and all 673 tests still passed:
  - the forced-password-change gate on both routes (`src/api/v1/me/routes.py:169,197`);
  - `avatar_url` in the `PATCH /me` response (`src/api/v1/me/routes.py:79`);
  - the user row lock that protects against erasure (`src/services/avatars.py:60`).
- [ ] **A key without the user prefix is not tested** - `src/services/avatars.py:88`. Removing the `startswith` check is not detected. Other users' keys are still refused by the pattern; only a bare `<hex>.png` would pass. Add that case to the malformed-key test.
- [ ] **A failed delete can leave an old avatar in storage with only a log line** - `src/services/avatars.py:72-77`. After replacement no row refers to the old key. The purge job for erased users (OI-03.1) therefore has to delete by the prefix `avatars/{user_id}/`, not by the stored key, which erasure also clears. Record this in OI-03.1.

### Already planned, not counted
- The spec lacks `502` on both routes and still names `ObjectStorage.confirm`: listed in Task 26.
- Unconfirmed uploads stay in the bucket until a lifecycle rule exists: listed in the plan's risks.

### Positive Notes
- No transaction or row lock is held during storage calls.
- Keys are random and tied to the user; other users' keys and path tricks return the same 404 as a missing object.
- The declared type is kept in the key and checked against the file's first bytes, so no extra column is needed.
- The previous object is deleted only after the commit, and a failed delete does not fail the request.
- `GET /me` keeps working when object storage is not configured.

## Verification Evidence
- Worktree: `uv run pytest -q` 673 passed, 1 warning; `ruff check .` passed; `ruff format --check .` 207 files formatted; `mypy .` no issues in 203 files.
- Probes in a scratch copy: 1 overlap case and 3 storage-failure cases, all reproduced as described.
- 12 mutations in a scratch copy, each against the full suite. Detected (4): active-account check, size check, deletion of rejected objects, and both same-key guards removed together. Not detected (8): the four under the first Minor item (the gate counts as two), the prefix check, and three that are covered by another guard (early return alone, same-key delete guard alone, profile row lock).
- DoD "no uncommitted changes" is not met: 7 modified and 3 new files are uncommitted, plus this review.

---

# Task 24 re-review: avatar fixes (uncommitted on `63fe053`, worktree `epic-01-p2-part10`) — 2026-12-24

## Summary
Both Major findings of the previous Task 24 review are fixed, and all gates pass. A stale overlapping confirm now gets `409 INVALID_STATE_TRANSITION` and the live avatar is kept; this was also confirmed with two real database sessions. Storage errors and timeouts now return `502 NOT_AVAILABLE`. No critical or major issues; 4 minor.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- None.

### Minor (Consider)
- [ ] **The overlap tests cannot detect the loss of the fresh re-read (fix this one first)** - `tests/integration/test_avatar_service.py:189`, `src/repositories/users.py:49`. Both overlapping confirms share one session, so they also share one `Profile` object. With `populate_existing=True` removed, all 689 tests pass, but a probe with two sessions fails: the stale confirm is accepted again, which is the original bug.
  **Fix:** add a test with two `AsyncSession`s on `migrated_engine`, like the one in `test_erasure_race.py`. Pause the first confirm in `scan` and let the second session confirm the same key and then a newer one. The probe did this: it passes on the current code and fails without `populate_existing`.
- [ ] **The hanging-delete test does not test the time limit** - `tests/integration/test_avatar_service.py:282,315`. `_hang` returns normally after 1 s, so with the limit in `_discard` removed the delete counts as successful and the test still passes.
  **Fix:** make `_hang` wait forever (`await Event().wait()`) and wrap the call in `wait_for`, or assert the `avatar.delete_failed` log event.
- [ ] **The early return for an already confirmed key is not tested** - `src/services/avatars.py:56`. Removing it passes all tests. It matters: without it, a retry is scanned again, and a rejected scan deletes the live object while the profile still points to it.
  **Fix:** confirm a key, mark it infected in the fake, confirm it again, and assert success with nothing deleted. The same loss remains possible, though unlikely, when two confirms of one key overlap and only the later scan rejects it, because `_discard` at line 69 does not check whether the key has become live (read in code, not reproduced).
- [ ] **The storage-failure log does not say what failed** - `src/services/avatars.py:107`. It records only the exception type, and the `DomainError` handler logs nothing, so the adapter's message is lost. A failed lookup, scan and presign look the same in the logs.
  **Fix:** pass the operation name to `_storage_call` and log it with `object_key`, as `_discard` already does. Log the adapter's message only if the port requires it to be free of signed URLs and credentials.

### Notes, not counted
- `confirm` can take about 30 s in the worst case (lookup, scan and delete, 10 s each). Check this against the proxy timeout when the real adapter is chosen.
- After the 409 the uploaded object is kept, so the client can send the same confirm again. The spec could say so.
- Still open from the previous review: OI-03.1 should say that the purge job deletes by the prefix `avatars/{user_id}/`. The `ObjectStorage.confirm` wording in the spec is planned for Task 26.

### Status of the previous findings
- Fixed: overlapping confirm (Major), storage failures as 500 (Major), missing tests for the password-change gate, `PATCH /me` `avatar_url`, the user row lock, and a key without the user prefix.
- Open: the OI-03.1 note.

### Positive Notes
- The previous key is copied before the storage calls, which avoids comparing the refreshed ORM object with itself; a test detects that mistake.
- An overlapping confirm of the same key returns success instead of a needless 409.
- One helper maps errors and sets the time limit for all three calls, and keeps the cause with `from exc`.
- The routes and the spec both list the new 409 and 502.

## Verification Evidence
- Worktree: `pytest -q` 689 passed, 1 warning; `ruff check .` passed; `ruff format --check .` 207 files formatted; `mypy .` no issues in 203 files. The avatar and erasure-race test files were run 3 more times: 42 passed each time.
- Two-session overlap probe in a scratch copy: passes on the current code, fails without `populate_existing`.
- 14 mutations in a scratch copy. Detected (10): stale-key check, locked same-key return, comparison with the live ORM attribute, storage time limit, error mapping, caught delete error, user row lock, prefix check, and the gate on both routes. Not detected by the full suite (4): the three under Minor, and the profile row lock, which the user row lock already covers.
- DoD "no uncommitted changes" is not met: 11 modified files (including this review) and 3 new files are uncommitted.

---

# Task 25 review: tenant isolation, permission matrix and route guards (commit `0d5a250`, worktree `epic-01-p2-part11`) — 2026-12-24

## Summary
The three test files do what Task 25 asks, and all gates pass. Removing any single tenant filter on the trainer endpoints makes a new test fail, as does widening a role. The main gap is the route-guard test: it checks only `/trainer/` and `/me`, so an unguarded admin route passes the whole suite. No critical issues; 1 major, 3 minor. No production code changed.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- [ ] **An unguarded admin route, or one under a new prefix, is not detected** - `tests/unit/test_route_guards.py:1,13-15`. The docstring says every new route is guarded by construction, but only two prefixes are checked. Reproduced: an open `GET /admin/leak` and an open `GET /players` were each added, and all 862 tests passed. Admin is the most exposed case: its router has no router-level guard (`src/api/v1/admin/routes.py`), so each handler must remember `_AdminDep`. The plan asked only for the two prefixes, so this is a gap in the plan too.
  **Fix:** check every route under `/api/v1`. Require `require_admin` for `/admin/`, the current rules for `/trainer/` and `/me`, and `get_principal` for the rest, with an explicit list of public routes and a reason for each.

### Minor (Consider)
- [ ] **A new endpoint can be left out of the matrix unnoticed** - `tests/e2e/test_permission_matrix.py:73`. Reproduced: a new `GET /me/extra` open to every role passes all tests. The matrix covers all current role-restricted P2 endpoints.
  **Fix:** compare the (method, path) pairs of the app with the matrix plus a list of deliberate exclusions, and fail on a difference.
- [ ] **The `/me` guard test accepts routes without the forced-password-change gate** - `tests/unit/test_route_guards.py:60-61`. `get_principal` alone is enough. With the gate removed from `/me/email-change`, no test for that route fails; the avatar routes and `PATCH /me` are covered by their own tests. The email-change gap was already reported in its own review.
  **Fix:** require `get_gated_principal`, and list `GET /me` and `POST /me/password` as the allowed exceptions. The separate role-guard condition is then unnecessary, because `require_role` depends on the gate.
- [ ] **The matrix does not check why a caller got 403** - `tests/e2e/test_permission_matrix.py:135`. Only the status is compared, so `FORBIDDEN`, `CHILD_FORBIDDEN` and `PASSWORD_CHANGE_REQUIRED` look the same.
  **Fix:** for 403 rows also assert `error_code`: `CHILD_FORBIDDEN` for a child on a route open to players, otherwise `FORBIDDEN`.

### Checked, not counted
- Leaving out the plan's `GET /coaches/{id}` cases is correct. The delivered route is `GET /public/coaches/{coach_id}`, cross-tenant by FR-043 and the API spec, and `tests/e2e/test_coaches.py` covers when a profile is hidden. The plan text (Tasks 20 and 25) still describes the old route.
- Each tenant in the isolation test has its own player. That `DELETE /trainer/players/{id}` leaves another trainer's link to a shared player alone is covered by `test__end_link__deactivates_only_this_trainers_link_and_audits`.

### Positive Notes
- Each isolation case repeats the request as the owner, so a 404 cannot come from a wrong path or a broken fixture.
- The data is compared before and after the foreign request, including the audit row count.
- The guard test walks the production app and fails if it finds no routes, so it cannot pass on an empty list.
- The matrix uses complete accounts, so refusals come from access rules and not from missing data.

## Verification Evidence
- Worktree: `uv run pytest -q` 862 passed, 1 warning; the three new files alone: 171 passed. `ruff check .` passed; `ruff format --check .` 210 files formatted; `mypy src tests` no issues in 206 files.
- 16 mutations in a scratch copy. Detected by the new tests (11): six tenant filters, trainer router guards, unguarded `/me` route, two widened roles, child guard. Detected only by older tests (1): ending every trainer's link. Not detected (3): unguarded admin route, unguarded route under a new prefix, new `/me` route missing from the matrix. Partly detected (1): the password-change gate removed from all `/me` routes that use it; no email-change test failed.
- DoD: the task's code is committed; only this review is uncommitted.

---

# Task 26 review: spec, manifest and README updates for P2 (uncommitted, worktree `epic-01-p2-part12`) — 2026-12-24

## Summary
The new text was compared with the code and no wrong statement was found in it. The endpoint sections are correct, but some general tables and comments of the API spec were not updated with them, so the spec contradicts itself in a few places. No critical issues; 1 major, 3 minor. No code changed.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- [ ] **General rows contradict the corrected endpoint sections** - `specs/api-designer-spec.md:22,84,103,1014`. A client developer who reads only the tables gets the old contract. `WRONG_LINK_KIND` is also named in the Task 26 list of corrections.
  - Line 22, "Impersonation": lists only admin routes and child login as rejecting `act`. `POST /me/email-change` rejects it too (`src/api/v1/me/routes.py`, P2-D20).
  - Line 84, `WRONG_LINK_KIND`: "coach_unique used by a non-coach". A non-player on `player_static` gets it too (P2-D12).
  - Line 103, `NOT_AVAILABLE`: "cross-epic gateway stub". It also covers object storage that is not configured, failed or timed out, and camp registration.
  - Line 1014, endpoint index: roles "any" for `/me/email-change`. Child logins and impersonated callers get `403`.

  **Fix:** update the four rows. Add an `**Auth:**` line to the `POST /me/email-change` section, which has none.

### Minor (Consider)
- [ ] **The switch-context comment gives a weaker rule than the code** - `specs/api-designer-spec.md:268`. It says the refresh token "must belong to the same user". The code requires the same refresh family (`SessionService.rotate`, `family_id`), as the new architecture section says. A token from the user's other device gets `401 REFRESH_INVALID`.
  **Fix:** "must belong to this session (same refresh family), else `401 REFRESH_INVALID`".
- [ ] **The purge rule misses uploads that finish after the purge** - `specs/architect-architecture.md:533-540`. A presigned URL lives 10 minutes (`_UPLOAD_TTL`, `src/services/avatars.py`) and erasure does not cancel it. If the purge runs straight after erasure, a later upload leaves personal data under the erased user's prefix.
  **Fix:** state that the purge runs, or runs again, after the upload URL lifetime has passed since `erased_at`.
- [ ] **The error code count is out of date** - `specs/api-designer-spec.md:1036`. It says 39, then 41 codes; the catalogue and `ErrorCode` both have 42. This was so before Task 26.
  **Fix:** remove the number.

### Checked, not counted
- The plan names `APP_PUBLIC_BASE_URL` for the README. That setting does not exist; the README correctly documents `FRONTEND_BASE_URL`.
- The requested additions are present: email-change `403` codes, limit and revocation rules, the avatar purge prefix, and the public coach route.
- After the avatar `409` the uploaded object is kept, so the client can confirm the same key again. The spec still does not say so (note from an earlier review).

### Positive Notes
- Decisions are referenced by `P2-D<n>` id instead of copying the plan's table.
- The purge section gives the reasons for deleting by prefix, and records that the port has no such operation yet.
- The architecture spec now says that the `smtp_email` and `s3_storage` modules do not exist.

## Verification Evidence
- `uv run pytest -q`: 866 passed, 1 warning. This includes the migration downgrade and upgrade round trip (`tests/integration/test_migrations.py`); the plan's `alembic` commands were not run separately.
- `ruff check .` passed; `ruff format --check .` 210 files formatted; `mypy src tests` no issues in 206 files; `git diff --check` clean.
- Error catalogue compared with `ErrorCode` by script: 42 codes each, no difference.
- New statements compared by reading with the routes, schemas, services, repositories, models and ports they describe.
- DoD "no uncommitted changes" is not met: the four documentation files and this review are uncommitted.

---

# Task 26 re-review: four stale rows in `api-designer-spec.md` (uncommitted, worktree `epic-01-p2-part12`) — 2026-12-24

## Summary
The Major finding of the Task 26 review is fixed. The four rows now match the code and the endpoint sections. The `IMPERSONATION_FORBIDDEN` and `CHILD_FORBIDDEN` rows are correct too. No critical or major issues; 5 minor, of which 4 are left over from the previous review. No code changed.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- None.

### Minor (Consider)
- [ ] **`POST /me/email-change` still has no `**Auth:**` line** - `specs/api-designer-spec.md:433`. This was part of the previous fix. The restrictions appear only in the status codes and in the index.
  **Fix:** add `**Auth:** Bearer, any role except a child login; not impersonated (P2-D20, D21).`
- [ ] **The index row for child login omits the impersonation rule** - `specs/api-designer-spec.md`, Endpoint Index, `/me/players/{player_id}/login`. It says "player (parent)", while the email-change row now names the same restriction.
  **Fix:** "player (parent), not impersonated".
- [ ] **Open from the previous review: switch-context comment** - `specs/api-designer-spec.md:268`. It says "same user"; the code requires the same refresh family.
- [ ] **Open from the previous review: purge timing** - `specs/architect-architecture.md`, "Avatar storage and purge". An upload that finishes after the purge is not covered (upload URL lifetime: 10 minutes).
- [ ] **Open from the previous review: error code count** - `specs/api-designer-spec.md`, Open Items. It says 39, then 41; there are 42.

### Checked, not counted
- `NOT_AVAILABLE` says "booking service failure". `CommitmentGuard` (`src/services/commitments.py`) turns only a timeout into `502`; any other adapter exception would be a `500`. The current stub cannot fail, so nothing is wrong today. The Epic-02 adapter must raise `NOT_AVAILABLE` itself, or the guard must catch its error type.

### Positive Notes
- The `WRONG_LINK_KIND` row also records that a trainer or super_admin gets the code before the link lookup, which matches the check order in `RegistrationService.redeem`.
- The `NOT_AVAILABLE` row includes the retry case of player removal, which the previous review had not listed.

## Verification Evidence
- Every place that raises `WRONG_LINK_KIND`, `NOT_AVAILABLE`, `IMPERSONATION_FORBIDDEN` or `CHILD_FORBIDDEN` in `src/` was compared with its catalogue row.
- `uv run pytest -q`: 866 passed, 1 warning. `ruff check .` passed; `ruff format --check .` 210 files formatted; `mypy src tests` no issues in 206 files; `git diff --check` clean before this section was added.
- DoD "no uncommitted changes" is not met: the documentation files and this review are uncommitted.

---

# P4 Tasks 1-6 review: purchase approvals (`a711122..b1b43f4`, worktree `epic-01-p4-part1`) — 2026-12-24

## Summary
The change follows the plan and TASK-002 R-03: committed lazy expiry, one effect under parallel approvals, scoped `404`, and a child guard on every route. No critical issues. 3 major issues, all about money moving when it should not; 7 minor. None can charge anyone today, because `UnavailablePurchaseGateway` always answers `502` and no code calls `ApprovalService.request` yet. Fix them before an Epic-02/05 adapter is connected.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- [x] **One token purchase can be charged twice** - `src/services/approvals.py:99-100`. When the child's flag is off, `request` returns `None` ("the caller may charge") before it looks for an open approval. Sequence: the child requests (row `pending`), the parent turns the flag off, the child buys the same subject again (`None`, the caller charges), the parent approves the old row, and the gateway charges again. Idempotency by `approval_id` does not help, because the direct charge has no approval id. Reproduced: `request` returned `None`, then `approve` called the gateway.
  **Fix:** call `find_pending` before the flag check. If an open row exists, return it, or close it in the same transaction before returning `None`. Add a test.
- [x] **A purchase can be recorded as denied after it was charged** - `src/services/approvals.py:276-286`. After the 5 s timeout the outcome at the gateway is unknown, but the row goes back to plain `pending`. The parent can then deny it, or it can expire. A failed commit after a successful gateway call has the same effect. P4-D2 covers only a repeated approve. Reproduced with a gateway that charges and then hangs: one charge, final status `denied`.
  **Fix:** decide this before the real adapter. Either commit an "approval in progress" marker before the call, which blocks deny and expiry until the outcome is known, or add a cancel/status operation to `PurchaseGateway` that deny and expiry must use. Record the decision next to P4-D2.
- [x] **The no-approval path skips the trainer link check** - `src/services/approvals.py:99-102`. With the flag off, `request` returns `None` for a trainer the child is no longer linked to, or one that is inactive. The same request with the flag on gives `404`. The docstring tells the caller it may charge, which contradicts the reason for P4-D3. Reproduced with an inactive link.
  **Fix:** move the `_is_linked` check above the flag check, and add a test.

### Minor (Consider)
- [ ] **A repeated request ignores changed terms** - `src/services/approvals.py:104-109`. The open row is matched on player and subject only. A repeat with another amount, currency type or trainer returns the old row: a request for 9900 cents returned the row for 100. The parent approves the old amount.
  **Fix:** compare the terms; on a difference expire the old row and create a new one, or raise a conflict.
- [ ] **A zero or negative amount gives a raw `IntegrityError`** - `src/services/approvals.py:86`. Only "exactly one amount" is checked; the database constraint catches the rest. Reproduced with 0.
  **Fix:** also raise `ValueError` when the amount is not positive.
- [ ] **The child's email links to a page the child cannot use** - `src/jobs/identity_jobs.py`, `notify_child_decision`. The link is `/approvals`, but every `/me/approvals` route answers `CHILD_FORBIDDEN` to a child. The plan specifies this link.
  **Fix:** choose a page that a child can open.
- [ ] **Erasure expires approvals without an audit row** - `src/repositories/erasure.py`, `scrub_approvals`. The lazy path and the sweeper both write `approval.expired`; erasure does not.
  **Fix:** return the ids and record them with `trigger=erasure`, or document that `user.erased` covers them.
- [ ] **`reserve` can fail if the nightly purge deletes the key at that moment** - `src/repositories/idempotency.py`, `reserve`. If the purge commits between the insert conflict and the select, `scalar_one()` raises and the client gets a `500`. Found by reading, not reproduced; the window is very small.
  **Fix:** use `scalar_one_or_none()` and retry the insert once.
- [ ] **`_apply` has nine parameters, passed by position** - `src/services/approvals.py:196-223`. Four of them are neighbouring strings, so a swap would pass type checking.
  **Fix:** group them in a frozen dataclass.
- [ ] **Two concurrency cases have no test** - `tests/integration/test_approval_races.py`. The race test uses ten different keys. Parallel calls with the same key, and two parallel `request` calls for one subject, are not covered. The parent row lock should serialise both.

### Checked, not counted
- Lock order: `request` and decisions take the parent row first, like erasure. No lock cycle was found with child removal, link changes, trainer deactivation or the sweeper.
- `NOTIFY_PARENT_SHARE_LINK_BLOCKED` and `SHARE_LINK_BLOCKED` are not used yet; they belong to Task 7.
- P4-D3, D4 and D6 are still marked CONFIRM in the plan.
- The specs do not yet list `INVALID_STATE_TRANSITION`, `CHILD_FORBIDDEN` or `IDEMPOTENCY_KEY_REUSED` for these routes. That is Task 12.

### Positive Notes
- The expiry boundary (`expires_at == now`) is the same in the list, the decision and the sweeper, and it is tested at exactly 48 h.
- Failed decisions release the idempotency key, so a `502` can be retried with the same key.
- Impersonated decisions record the admin, also when the row expires lazily, with tests for both.
- Erasure removes the parent's notes and the stored responses that contain them.

## Verification Evidence
- `uv run pytest -q`: 928 passed, 1 warning. `ruff check .` passed; `ruff format --check .` 222 files formatted; `mypy src tests` no issues in 218 files; `git diff --check` clean.
- The three major issues, the changed-terms case and the zero-amount case were reproduced with a temporary test file, which was removed afterwards.
- No source or test file was changed by this review.
- DoD "no uncommitted changes" is not met: `tasks/TASK-001/writing-plans-plan-p4.md` is untracked, and this review is uncommitted.

---

# P4 Tasks 1-6 fix review: flag-off order, trainer link check, timeout marker (uncommitted, on top of `b1b43f4`) — 2026-12-24

## Summary
Two of the three major findings are fixed: the open row is looked up before the flag check, and the trainer link is checked on both paths. The third, a purchase recorded as denied after it was charged, is fixed only when the service's own 5 s timeout fires. No critical issues; 2 major and 5 minor. As before, nobody can be charged today, because the stub gateway always answers `502` and nothing calls `ApprovalService.request`. Fix both major issues before an Epic-02/05 adapter is connected.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- [ ] **A charged purchase can still be recorded as denied when the adapter reports the failure** - `src/services/approvals.py:295-308`, `src/core/ports.py:66-71`. The marker is set only on `TimeoutError`. The port tells adapters to raise `DomainError(NOT_AVAILABLE)` on failure, so an adapter that maps its own read timeout or a dropped connection to that error causes a rollback with no marker. Reproduced with a gateway that charges and then raises `NOT_AVAILABLE`: one charge, no marker, deny succeeds, final status `denied`.
  **Fix:** make the port separate "declined, nothing charged" from "outcome unknown", for example with two exception types. Treat every unknown outcome like the timeout. The stub must report "nothing charged", otherwise every approve today would set the marker.
- [ ] **A marked row can stay open forever** - `src/services/approvals.py:245-262, 286-294`. Only a successful approve ends the marked state. Two cases reproduced, both with no charge made:
  1. After the timeout the trainer link ends. Approve and deny both answer `409 INVALID_STATE_TRANSITION`.
  2. After the timeout the gateway definitively declines the retry (for example "event is full"). The marker stays, so deny answers `409` as well.

  Thirty days later both rows were still `pending`. The sweeper skips them, the parent sees them in the pending list, and the deny message says "Approve again to confirm it", which cannot work. While the link is active, a repeated request for that subject also returns the stuck row.
  **Fix:** clear the marker when the gateway reports that nothing was charged. For an ended link, add a status or cancel operation to `PurchaseGateway` and use it to resolve the row; skipping the link check on a retry could charge for a relationship that has ended. Until that operation exists, record who resolves such rows and how.

### Minor (Consider)
- [ ] **The timeout now commits the caller's transaction, which is unsafe for an adapter that shares its session** - `src/services/approvals.py:246-257`. The API spec says approve calls the owning service "in the same transaction". With a test gateway on the same session, a write made before the timeout was committed although the purchase was unfinished. When the timeout interrupted a running query, the result was a raw `PendingRollbackError` instead of `502`. The current port has no session parameter, so this needs a future adapter to happen.
  **Fix:** state in the port docstring that the adapter must not use the caller's session, and correct the API spec sentence.
- [ ] **A second timeout overwrites the first marker time** - `src/services/approvals.py:247`. Reconciliation needs the time of the first uncertain call; only the audit log keeps it.
  **Fix:** set the marker only when it is `None`.
- [ ] **The marker stays set after a successful retry** - `src/services/approvals.py:269-270`. An `approved` row still looks unconfirmed, so a reconciliation query must also filter by status, and the column comment does not say so.
  **Fix:** clear it on approval (the audit row keeps the history), or document the rule.
- [ ] **The parent cannot see that a payment is unconfirmed** - `ApprovalView`, `src/services/approvals.py:41-54`. The list shows a normal `pending` row, possibly with `expires_at` in the past, and deny fails unexpectedly.
  **Fix:** expose a flag such as `is_charge_unconfirmed`, or record that the UI relies on the `409`.
- [ ] **Three marker behaviours have no test** - erasure of a marked row (the spec says the marker is kept), the audit actor for an impersonated approve that times out, and a repeated timeout.

### Status of the previous review
- Major 1 (flag-off order): fixed. Major 3 (trainer link check): fixed. Both have tests.
- Major 2 (denied after charge): partly fixed; see the first major issue above. Its checkbox in the previous section is ticked too early.
- Minor "two concurrency cases have no test": fixed. The other 6 minor findings are still open.

### Checked, not counted
- The expiry rule matches in `effective_status`, the list and the sweeper, including the marker.
- Migration `0006` adds one nullable column without a default, so it needs no table rewrite. The downgrade drops the marker data.
- A failed commit after a successful call, and a cancelled request, leave no marker. The architecture spec records this as a known gap for Epic-05.

### Positive Notes
- The error is returned, not raised, so the marker and its audit row are committed. This follows the existing commit-then-raise rule.
- The strict xfail markers were removed and the tests kept, so the original bugs are now guarded.
- The retry test covers deny, sweeper, both lists, a repeated request and the final approve after 48 h.

## Verification Evidence
- `uv run pytest -q`: 939 passed, 1 warning (JWT test key length), no xfail left. `ruff check .` passed; `ruff format --check .` 223 files formatted; `mypy .` no issues in 219 files; `git diff --check` clean before this section was added.
- Both major issues and the shared-session case were reproduced with a temporary test file, which was removed afterwards.
- No source or test file was changed by this review.
- DoD "no uncommitted changes" is not met: the fix, migration `0006`, the tests and the task documents are uncommitted.

---

# P4 Tasks 1-6 second fix review: unknown gateway outcomes and `PurchaseGateway.cancel` (uncommitted, on top of `b1b43f4`) — 2026-12-24

## Summary
Both major findings of the previous review are fixed. Every gateway failure except `PurchaseNotChargedError` now sets the marker, and a declined retry or an ended link can clear it. One new major issue remains: while the trainer link is active, a parent can leave the marked state only by approving again, which can take a payment they no longer want. No critical issues; 1 major and 4 new minor. Nobody can be charged today, because the stub gateway always answers `502` and nothing calls `ApprovalService.request`. Fix the major issue before an Epic-02/05 adapter is connected.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- [ ] **After an unknown outcome the parent cannot refuse, and approving again can make a new charge long after 48 h** - `src/services/approvals.py:273-277, 306-317, 373`. Deny on a marked row always answers `409` with "Approve again to confirm it". With an active link, that approve calls `complete`, not a status check. If the first attempt never reached the gateway, it makes the first real charge. The marker also turns off expiry, so BR-009 (48 h) no longer limits it. Reproduced: the connection dropped before any charge; 30 days later deny answered `409`, and approve charged the purchase (0 charges before, 1 after).
  **Fix:** let deny on a marked row call `PurchaseGateway.cancel`. `NOT_CHARGED`: clear the marker and deny. `CHARGED`: record the row as approved and answer `409`, so the parent knows the payment exists. Unknown: keep the marker and answer `502`. For approve on a marked row past `expires_at`, also use `cancel` instead of `complete`. Update R-03, P4-D2 and the deny message.

### Minor (Consider)
- [ ] **The port does not say what `complete` must do after `cancel`** - `src/core/ports.py:97-102`, `tests/fakes/purchases.py:41-44`. `cancel` promises that no charge can happen later, but the service leaves the row `pending`. If the trainer link becomes active again within 48 h, approve calls `complete` for the cancelled id. Reproduced with the fake: it charged after `NOT_CHARGED`. An adapter that keeps the promise would decline every approve, and the child's repeated request would return this row until it is denied or expires.
  **Fix:** close the row after `NOT_CHARGED`, or state in the port that `complete` then raises `PurchaseNotChargedError`. Make the fake follow the rule. State also that `cancel` can be repeated, because the commit after it can fail.
- [ ] **Any answer from `cancel` other than `CHARGED` counts as "not charged"** - `src/services/approvals.py:335-337`. An adapter that returned `None` cleared the marker (reproduced). Type checking normally prevents this, but the default is the unsafe one.
  **Fix:** clear the marker only for `ChargeState.NOT_CHARGED`; treat anything else as unknown.
- [ ] **A failing `cancel` has no test** - `src/services/approvals.py:333-334` is not run by the suite. A temporary test showed the correct result for an exception and for a timeout: `502`, and the marker stays.
  **Fix:** add both cases.
- [ ] **The API spec contradicts the port** - `specs/api-designer-spec.md:690-691`. It still says approve calls the owning service "in the same transaction", while the port now forbids the caller's session. The new `409` text also describes only a refused approve after an ended link; approve can now answer `200` there when the earlier charge is confirmed.
  **Fix:** correct both sentences.

### Status of the previous review
- Major 1 (adapter-reported failure set no marker): fixed, tested with `NOT_AVAILABLE` and `ConnectionError` after a charge.
- Major 2 (marked row open forever): both reproduced cases are fixed and tested. A row that nobody retries stays `pending`; R-03 assigns it to Epic-05 reconciliation.
- Minor "second timeout overwrites the first marker time": fixed, without a test.
- Minor "adapter that shares the session": the port docstring is fixed, the API spec is not (see above).
- Still open: the marker stays set after a successful retry; the parent cannot see that a payment is unconfirmed; no tests for erasure of a marked row, the audit actor of an impersonated unknown outcome, or a repeated unknown outcome.
- The other 6 minor findings of the first P4 review are still open.

### Checked, not counted
- The broad `except Exception` covers only the gateway call, so database errors are not mistaken for an unknown charge. The log has the error type, not the adapter's message.
- A first-attempt `PurchaseNotChargedError` rolls back, so today's stub leaves the row `pending`, unmarked and deniable.
- `effective_status`, the list and the sweeper still use the same expiry rule.
- A cancelled request and a commit that fails after a charge still leave no marker; R-03 records this gap.

### Positive Notes
- The safe default is right: an adapter must state that nothing was charged, and everything else blocks deny and expiry.
- An ended link never leads to a new charge, but a charge that already happened is still recorded as approved.
- The outcome changes are audited as `approval.charge_unconfirmed` and `approval.charge_not_taken`.

## Verification Evidence
- `uv run pytest -q`: 944 passed, 1 warning. Coverage 99% total, `services/approvals.py` 97% (lines 97, 108, 320, 333-334, 342 not run).
- `ruff check .` passed; `ruff format --check .` 223 files formatted; `mypy .` no issues in 219 files; `git diff --check` clean before this section was added.
- The major issue, the approve after `cancel` and the `None` answer were reproduced with a temporary test file, which was removed afterwards.
- No source or test file was changed by this review.
- DoD "no uncommitted changes" is not met: the fixes, migration `0006`, the tests and the task documents are uncommitted.

---

# P4 Tasks 1-6 third fix review: deny and overdue approve settle through `cancel` (uncommitted, on top of `b1b43f4`) — 2026-12-24

## Summary
The open major finding is fixed. Deny on a marked row now calls `PurchaseGateway.cancel`, and approve after `expires_at` no longer calls `complete`, so neither can start a new charge. No critical or major issues; 5 minor. Fix the first two before an Epic-02/05 adapter is connected. Nobody can be charged today, because the stub gateway always answers `502` and nothing calls `ApprovalService.request`.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- None.

### Minor (Consider)
- [ ] **A plain string `"charged"` from `cancel` is treated as "not charged"** - `src/services/approvals.py:261, 357, 365`. `ChargeState` is a `StrEnum`, so the new guard (`charge not in (...)`) accepts the string by equality, but the later checks use `is` and miss it. Reproduced: one charge, `cancel` returned `"charged"`, the row ended as `denied` with the marker cleared. Type checking prevents this only when the adapter is fully typed.
  **Fix:** guard with `isinstance(charge, ChargeState)`, and add the string case to `test__deny__unrecognised_cancel_answer_keeps_the_row_marked`.
- [ ] **Approve can still charge an id that was already cancelled** (open from the second fix review) - `src/core/ports.py:100-106`, `src/services/approvals.py:325-331`, `tests/fakes/purchases.py`. After an ended link and `NOT_CHARGED`, the row stays `pending`. When the link became active again within 48 h, approve called `complete` and the fake charged (reproduced). The port promises that no charge can happen after `NOT_CHARGED`, but does not say what `complete` must then do. A commit that fails after deny's `cancel` leads to the same call.
  **Fix:** state in the port that `complete` after `NOT_CHARGED` raises `PurchaseNotChargedError`, and make the fake do so; or close the row when `cancel` answers `NOT_CHARGED`.
- [ ] **The port does not say how `cancel` reports failure** - `src/core/ports.py:86-87`. The class docstring says to raise `PurchaseNotChargedError` when nothing was charged, without limiting it to `complete`. If `cancel` raises it, the service treats the outcome as unknown: `502`, marker kept (reproduced). This is safe, but the row stays stuck for as long as the adapter answers that way.
  **Fix:** say that `cancel` reports this only through `ChargeState.NOT_CHARGED`, or accept the exception as `NOT_CHARGED`.
- [ ] **`_apply` now mixes the deny settlement with the general flow** - `src/services/approvals.py:223-290`. It has nine parameters and handles the `cancel` answers inline, while approve does the same in `_complete_purchase` and `_settle_without_charging`. The `charge_not_taken` step exists twice (lines 271-272 and 305-306).
  **Fix:** move the deny branch into its own method and group the actor fields in a frozen dataclass (also covers the open nine-parameter finding).
- [ ] **P4-D2 in the plan is out of date, and one path has no test** - `tasks/TASK-001/writing-plans-plan-p4.md:32`, `src/services/approvals.py:344`. P4-D2 still says the marker "blocks deny" and that `cancel` is used only for an ended link; R-03 is correct. Line 344 (a first attempt declined with `PurchaseNotChargedError`), the path today's stub takes on every approve, is not run by the suite.
  **Fix:** update P4-D2 and add a test that such a row stays `pending`, unmarked and deniable.

### Status of the second fix review
- Major (parent cannot refuse; approve charges after 48 h): fixed. Tests cover deny with and without a charge, before and after 48 h, and overdue approve with an active and an ended link.
- Minor "any other answer counts as not charged": fixed for `None`, not for a plain string (see above).
- Minor "failing `cancel` has no test": fixed for an exception and a timeout.
- Minor "API spec contradicts the port": fixed.
- Minor "`complete` after `cancel`": repeatable `cancel` is now documented; the rest is open (see above).
- Tests for erasure of a marked row, an impersonated unknown outcome and a repeated unknown outcome were added.
- Still open: the marker stays set on an `approved` row (seen again after a refused deny); the parent cannot see that a payment is unconfirmed; the other 6 minor findings of the first P4 review, including the nine parameters.

### Checked, not counted
- Deny on an overdue marked row ends as `denied`, not `expired`. R-03 records this.
- After `CHARGED`, deny commits the `approved` status and its audit row, then answers `409`; the parent's note is not stored and no "denied" mail is queued.
- An unknown `cancel` answer keeps the first marker time, releases the idempotency key and answers `502`, so the same request can be retried.
- `cancel` runs under the parent row lock with the same 5 s limit as `complete`.
- A marked row that nobody retries, a commit that fails after a charge and a cancelled request are left to Epic-05 reconciliation, as R-03 says.

### Positive Notes
- Overdue approve is decided before the link check, so there is one rule: past 48 h, never charge.
- A refused deny tells the parent that the payment exists, and the stored status matches it.

## Verification Evidence
- `uv run pytest -q`: 955 passed, 1 warning (JWT test key length), no xfail. Coverage 99% total, `services/approvals.py` 98% (lines 97, 108, 344, 372 not run).
- `ruff check .` passed; `ruff format --check .` 223 files formatted; `mypy src tests` no issues in 219 files; `git diff --check` clean before this section was added.
- The string answer, the approve after `cancel`, the exception from `cancel` and the marker on an approved row were reproduced with a temporary test file, which was removed afterwards.
- No source or test file was changed by this review.
- DoD "no uncommitted changes" is not met: the fixes, migration `0006`, the tests and the task documents are uncommitted.

---

# P4 Tasks 1-6 fourth fix review: `isinstance` guard, `complete` after `cancel`, P4-D2 (uncommitted, on top of `b1b43f4`) — 2026-12-24

## Summary
The three requested fixes are correct and tested. No critical or major issues; 5 minor, of which 3 were already open. None of them can cause a charge. Nobody can be charged today, because the stub gateway always answers `502` and nothing calls `ApprovalService.request`. Decide the first two before an Epic-02/05 adapter is connected.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- None.

### Minor (Consider)
- [ ] **A cancelled approval stays open although it can never be approved** - `src/services/approvals.py:112-117, 305-307, 325-331`. After an ended link and `NOT_CHARGED`, the row stays `pending` without a marker. The new port rule makes every later `complete` for this id fail. Reproduced: after the link became active again, the child's repeated request returned the same row, and approve answered `502 NOT_AVAILABLE`. The purchase is blocked until the parent denies the row or 48 h pass, and `502` wrongly suggests that a retry can help.
  **Fix:** close the row when `cancel` answers `NOT_CHARGED` on approve (for example as `expired`, as the overdue path does), so that the child can open a new request. Update R-03.
- [ ] **The port does not say how `cancel` reports "not charged"** (open from the third fix review) - `src/core/ports.py:86-87, 100-107`. The class docstring asks for `PurchaseNotChargedError` when nothing was charged, without limiting it to `complete`. If `cancel` raises it, deny answers `502` and the marker stays (reproduced). This is safe, but the row stays stuck while the adapter answers that way.
  **Fix:** say that `cancel` reports this only through `ChargeState.NOT_CHARGED`, or accept the exception as `NOT_CHARGED`.
- [ ] **`_apply` mixes the deny settlement with the general flow** (open from the third fix review) - `src/services/approvals.py:223-290`. Nine parameters, and the `charge_not_taken` step exists twice.
  **Fix:** move the deny branch into its own method and group the actor fields in a frozen dataclass.
- [ ] **The marker stays set on an `approved` row** (open from earlier reviews) - `src/services/approvals.py:263, 284`. Reproduced after a refused deny. Reconciliation that selects by `charge_unconfirmed_at IS NOT NULL` would also pick up settled rows.
  **Fix:** clear the marker when the charge is confirmed, or state in R-03 that reconciliation must also filter by status.
- [ ] **Two texts are still out of date** - `tasks/TASK-001/writing-plans-plan-p4.md:32`, `src/models/approvals.py:71`. The reason column of P4-D2 still quotes "call inside the same transaction", which the API spec no longer says. The model comment says a marked row "must not be denied", but deny is now allowed after `cancel` settles the outcome.
  **Fix:** correct both sentences.

### Status of the third fix review
- Plain string from `cancel` treated as "not charged": fixed with `isinstance(charge, ChargeState)`. Tested with `None`, `"charged"` and `"not_charged"`; the row stays `pending` and marked.
- Approve can charge a cancelled id: fixed in the port contract and the fake, and tested after a relink. The leftover open row is the first finding above.
- P4-D2 out of date: the decision text is fixed, one phrase in the reason column is left. The missing test for a declined first attempt was added.
- `cancel` failure contract and `_apply` structure: still open, see above.
- Also still open: the parent cannot see that a payment is unconfirmed, and the other minor findings of the first P4 review.

### Checked, not counted
- If the commit after deny's `cancel` fails, the marker is still set. A repeated deny calls `cancel` again; an approve gets `PurchaseNotChargedError`, which clears the marker. Neither charges.
- The rule for `complete` after `cancel` binds the future adapter. The service cannot enforce it, so the adapter needs its own contract test.
- An unrecognised `cancel` answer is logged with the error type only.

### Positive Notes
- The guard checks the type, so only a real `ChargeState` can clear the marker.
- The port now gives an adapter author a testable rule, and the fake follows it.

## Verification Evidence
- `uv run pytest -q`: 959 passed, 1 warning (JWT test key length).
- `ruff check .` passed; `ruff format --check .` 223 files formatted; `mypy src tests` no issues in 219 files; `git diff --check` clean before this section was added.
- The three approval test files: 58 passed; `services/approvals.py` 99% covered by them (lines 97, 108, 372 not run).
- The leftover open row, the exception from `cancel` and the marker on an approved row were reproduced with a temporary test file, which was removed afterwards.
- No source or test file was changed by this review.
- DoD "no uncommitted changes" is not met: the fixes, migration `0006`, the tests and the task documents are uncommitted.

---

# P4 Task 7 review: throttled parent notice for child share-link attempts (uncommitted on `506fc53`, worktree `epic-01-p4-part2`) — 2026-12-24

## Summary
The change follows the plan and is correct on the main path: the child still gets `403 CHILD_CANNOT_REDEEM`, and the parent notice is queued in a second transaction because the refusal rolls back the first. No critical or major issues; 6 minor. Decide the first one before merge: it lets a child switch the notice off.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- None.

### Minor (Consider)
- [x] **An invalid code uses up the daily notice** - `src/services/registration.py:228-245`. The limiter runs before `find_redeemable`. Reproduced: one well-shaped unknown code, then a valid code, queues 0 notices. A child can repeat this every day, and an expired link has the same effect by accident. The plan accepts this and names the alternative.
  **Fix:** look up the link first and call `hit` only for a redeemable code. This costs one more query per blocked attempt, and those are already rate limited. Add the invalid-then-valid case as a test.
- [x] **A database error in the notice replaces the `403`** - `src/services/registration.py:164-167, 238-245`. The docstring says "best effort", but only `RedisError` is handled. Reproduced: an `OperationalError` from `find_redeemable` leaves `redeem` instead of `CHILD_CANNOT_REDEEM`, and the daily slot is already used, so a retry sends no notice.
  **Fix:** also catch `SQLAlchemyError` around the second transaction, log `share_link.notice_skipped` and return. Add a test.
- [x] **The limit is per UTC day, not per 24 h** - `src/core/rate_limit.py:27, 59-63`. `RateLimiter` uses fixed windows, so 86400 s windows start at 00:00 UTC. Reproduced: attempts at 23:59 and 00:01 queue 2 notices. P4-D7 says "once per child per 24 h". The flood protection still holds.
  **Fix:** change P4-D7 to "per UTC day", or use a `SET NX EX 86400` key.
- [x] **An admin who impersonates the child triggers the parent mail** - `src/services/registration.py:166`. `act_user_id` is not checked. Reproduced: 1 notice queued. The parent is told about an attempt the child did not make, and the child's slot is used.
  **Fix:** skip the notice when `act_user_id` is set, or record that this is intended.
- [x] **A coach invitation also triggers the notice** - `src/services/registration.py:240`. `find_redeemable` accepts both link kinds. Reproduced with a `coach_unique` link. The parent cannot use such a link for the child.
  **Fix:** notify only for `ShareLinkKind.PLAYER_STATIC`, or state in P4-D7 that every kind counts.
- [x] **The API spec is out of date** - `specs/api-designer-spec.md:74` still says that the parent notification is deferred to P4. The final P4 documentation task does not list this row.
  **Fix:** update the row here or add it to that task.

### Checked, not counted
- A failed enqueue is logged in `ArqJobQueue.flush` and does not change the `403`; the notice is then lost for the day.
- The job reads the parent's address at send time and skips an inactive parent, a synthetic address and a removed child profile.
- The job is registered in `WorkerSettings`; `keep_result = 0` lets the same `job_id` be queued again the next day.
- The mail links to `/players` and does not name the child. This is the current `EmailSender` contract.

### Positive Notes
- The limiter key hashes the child id, and the response does not reveal whether the code was valid.
- The tests cover the throttle, the next day, an unknown code and a Redis outage.

## Verification Evidence
- `uv run pytest -q`: 966 passed, 1 warning (JWT test key length).
- `ruff check .` passed; `ruff format --check .` 223 files formatted; `mypy .` no issues in 219 files; `git diff --check` clean before this section was added.
- The first five findings were reproduced with a temporary test file, which was removed afterwards.
- No source or test file was changed by this review.
- DoD "no uncommitted changes" is not met: the change is uncommitted.

### Resolution (2026-12-24)
- All 6 minor findings are fixed. The window stays fixed (`RateLimiter` unchanged); P4-D7 now says "per UTC day".
- The notice is sent only for `player_static` links and never for an impersonated attempt.
- `OSError` is caught together with `RedisError` and `SQLAlchemyError`.

---

# P4 Task 7 re-review: fixes for the parent-notice findings (uncommitted on `506fc53`, worktree `epic-01-p4-part2`) — 2026-12-24

## Summary
All 6 findings of the previous review are fixed, and the fixes match P4-D7 and the API spec row. No critical or major issues; 2 new minor ones, neither blocks the merge.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- None.

### Minor (Consider)
- [ ] **The `OSError` branch has no test** - `src/services/registration.py:248`. The outage tests raise `redis.ConnectionError` and `OperationalError`; no test raises `OSError`, so removing it from the `except` would go unnoticed and a refused database connection would replace the `403`.
  **Fix:** parametrise `test__redeem__child_refusal_survives_a_database_error_and_keeps_the_notice` over `OperationalError(...)` and `ConnectionRefusedError()`.
- [ ] **`redeem` is long and now nested one level deeper** - `src/services/registration.py:119-175`. The whole transaction body, including the `match`, sits inside `try` / `async with`.
  **Fix:** move the transaction body to a private method, as `register` does with `_create_account`. `redeem` then keeps the error handling and the cache invalidation.

### Previous findings
| Finding | Status | Evidence |
|:---|:---|:---|
| Invalid code uses up the notice | Fixed | `find_redeemable` runs before `hit`; invalid-then-valid test |
| Database error replaces the `403` | Fixed | `SQLAlchemyError` and `OSError` caught and logged; the test also shows that the slot is kept |
| Per UTC day, not per 24 h | Fixed | P4-D7 and the spec row say "per UTC day"; the limiter is unchanged |
| Impersonated attempt mails the parent | Fixed | `act_user_id is None` check; the route passes `principal.act`; test |
| Coach link mails the parent | Fixed | `PLAYER_STATIC` check before the limiter; test |
| API spec row out of date | Fixed | `specs/api-designer-spec.md:74` |

### Checked, not counted
- If the enqueue fails after the limiter hit, the notice is lost until the next UTC day. The spec says "best effort", and `ArqJobQueue.flush` logs the failure.
- The Redis call now runs inside a read transaction that holds no row locks.
- `except A, B, C:` without parentheses is valid here: the project requires Python 3.14.

### Positive Notes
- The bare `raise` returns the original refusal, so a failed notice cannot change the response.
- The log entry holds the child id, not the share code.

## Verification Evidence
- `uv run pytest -q`: 970 passed, 1 warning (JWT test key length).
- `ruff check .` passed; `ruff format --check .` 223 files formatted; `mypy src tests` no issues in 219 files; `git diff --check` clean before this section was added.
- No source or test file was changed by this review.
- DoD "no uncommitted changes" is not met: the change is uncommitted.

---

# P4 Tasks 8-10 review: SVG sanitiser, `BrandingService`, branding routes (uncommitted on `ddcf9e8`, worktree `epic-01-p4-part3`) — 2026-12-24

## Summary
The change follows the plan and the layering, and all gates pass. Tenant isolation, locking and the upload/publish split are sound. One major issue should be fixed before merge: a 2 MiB SVG can occupy a worker thread for more than eight minutes. The minor issues do not block.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- [x] **SVG sanitising takes quadratic time, so one upload can tie up the process** - `src/core/svg.py:60-65`. `element.remove(child)` searches and shifts the child list on every call. Alternating allowed and disallowed siblings (`<g/><a/>...`) took 7.7 s at 0.4 MB and 45.9 s at 0.8 MB. At the 2 MiB cap it had not finished when the 550 s limit for the whole probe expired. The work runs in a thread that cannot be cancelled, has no timeout and competes for the GIL with every other request. Any trainer account can trigger it, and can repeat it.
  **Fix:** collect the allowed children and assign them once with `element[:] = kept`. A prototype of this handled the same 2 MiB file in 0.68 s. Add a test with many disallowed siblings.

### Minor (Consider)
- [x] **CSS image functions other than `url()` keep external references** - `src/core/svg.py:68-76`. `mask="image-set('https://evil.test/x.png' 1x)"`, `cross-fade('https://...')` and `src('https://...')` all pass unchanged, because the check only looks for `url`. A browser that supports them could fetch the address when the SVG is opened directly (browser behaviour not tested). No script execution was found.
  **Fix:** for every attribute except `transform` and `gradientTransform`, allow `(` only in a local `url(#id)` or a colour function (`rgb`, `rgba`, `hsl`, `hsla`). Add the three cases to `test__sanitise_svg__strips_active_content`.
- [ ] **Common SVG exports lose their colours without an error** - `src/core/svg.py:13-33`. `<style>` and `style=` are dropped, as are `fill="url('#g')"` and `fill="url(#g) red"`. Logos coloured that way are published in default black with a `200`. Dropping CSS is the safe choice and follows the plan, but the trainer is not told.
  **Fix:** accept the quoted local form, and document the presentation-attribute requirement in the API spec.
- [x] **A write that times out can leave a public object behind** - `src/services/branding.py:131-137`. The write is outside the `try`, so `_discard_unreferenced` does not run. Reproduced: the store finished the write, the call timed out, and `logos/...` stayed with no row pointing to it. A database error in `_save_logo` is not a `DomainError`, so it skips the cleanup too.
  **Fix:** move the write inside the `try` and also clean up on `SQLAlchemyError`, without letting a cleanup failure hide the original error.
- [ ] **A deactivated trainer's branding stays public for up to 5 minutes** - `src/services/admin.py:215`. Erasure clears the public cache key, but deactivation does not. Reproduced: `public_branding("acme")` still returned the trainer after `deactivate`. The client-side `max-age=300` adds its own delay.
  **Fix:** call `forget_public` after the commit in `_set_active` for trainers, or record the 5 minute bound as accepted.
- [ ] **An unreadable cache entry becomes a 500** - `src/services/branding.py:233`. `PublicBrandingView(**loads(raw))` raises `TypeError` if a release changes the fields, until the entry expires. By inspection, not reproduced.
  **Fix:** treat `TypeError` and `ValueError` as a cache miss, or put a version in the key.
- [ ] **Documentation is behind the code** - `src/core/ports.py:128` still says "File bytes never pass through this API", which `read` and `write` now contradict. `specs/api-designer-spec.md:791-821` omits the `409 INVALID_STATE_TRANSITION` and `NOT_AVAILABLE` responses of `logo/confirm`.

### Checked, not counted
- Overwriting an upload between the scan and the read is excluded by the adapter requirement on `ObjectStorage` (no overwrite of an existing object). The real adapter must enforce it.
- Erasure clears `logo_key` but leaves the public logo object. This is the open item OI-03.1.
- A public read that races an update can cache the old view for up to 300 s. The TTL bounds it.
- The public route inherits the per-IP rate limit from the router.

### Positive Notes
- Only validated bytes reach a public key, and SVG output is always re-serialised from the cleaned tree.
- Object keys are matched against the caller's own prefix; the two-tenant test covers it.
- Trainer row `FOR SHARE`, then profile `FOR UPDATE`, matches the R-02 lock order against erasure.
- Moving the storage helpers to `storage_calls.py` removed duplication without changing avatar behaviour.
- Erasure now clears all new branding fields and the cache key of the old slug.

## Verification Evidence
- `uv run pytest -q`: 1034 passed, 1 warning (JWT test key length).
- `ruff check .` passed; `ruff format --check .` 233 files formatted; `mypy .` no issues in 229 files; `git diff --check` clean before this section was added.
- Sanitiser timings and bypasses came from scratch scripts. The write-timeout and deactivation findings came from a temporary test file, which was removed afterwards.
- No source or test file was changed by this review.
- `pip-audit` 2.10.1 on the locked dependencies: no known vulnerabilities (NFR-008).
- DoD "no uncommitted changes" is not met: the change is uncommitted.

---

# P4 Tasks 8-10 re-review: fixes for SVG cleaning, CSS references and leftover logo objects (uncommitted on `ddcf9e8`, worktree `epic-01-p4-part3`) — 2026-12-24

## Summary
The three reported cases are fixed and all gates pass. Two major issues remain. A different SVG shape still takes quadratic time (94 s at the upload cap), and the new cleanup can delete a logo that a parallel request is about to save. Both were reproduced. Fix them before merge.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- [x] **A long namespace URI still makes SVG parsing quadratic** - `src/core/svg.py:48`. The parser builds the full `{uri}name` string for every element, so the cost is URI length times element count. A document with `xmlns:y="uuu..."` and many `<y:a/>` took 1.4 s at 0.26 MB, 5.5 s at 0.52 MB and 94.2 s at 2 MiB. Almost all of it is in `fromstring`, before `_clean` runs, so the sibling fix does not help. Any trainer can repeat it, and each request holds a worker thread that cannot be cancelled. The event loop stayed responsive in the probe (worst delay 18 ms), so the risk is exhausted threads and CPU, not a frozen loop.
  **Fix:** reject long namespace URIs while parsing. Prototype: build `DefusedXMLParser(forbid_dtd=True)`, set `parser.parser.StartNamespaceDeclHandler` to raise a `ValueError` above 256 characters, then feed the data. The 2 MiB file was rejected at once, and the worst allowed URI length parsed in 0.44 s. Add this shape to the linear-time test.
- [x] **The cleanup can delete a logo that a parallel confirm is saving** - `src/services/branding.py:138-141,189-202`. Two confirms of one upload share `published_key`. If A has written but not saved, and B's write times out, B sees that the key is not live and deletes the object. A then saves `logo_key` and returns `200` for a missing object. The upload is discarded too, and a retry returns early at line 127, so the trainer must upload again. Reproduced. The window is narrow, but this fix widened it by running the cleanup after failed writes. The row lock does not help, because the delete happens after it is released and A's save comes later.
  **Fix:** give each attempt its own public key, for example `logos/{trainer}/{upload_id}/{attempt_id}.{ext}`, so a failed attempt can only delete its own object. Compare the `{upload_id}` part to recognise a retry and a parallel confirm that already succeeded.

### Minor (Consider)
- [x] **A lost database connection skips the cleanup** - `src/services/branding.py:138,195`. asyncpg connection errors reach the service as `OSError`, as `registration.py:248` and `api/impersonation.py:34` already note. Raised from the save, the public object stays behind. Raised inside the cleanup, it replaces the original error. Both reproduced by injecting `ConnectionRefusedError`.
  **Fix:** add `OSError` to both `except` clauses, with one test for each.
- [x] **No test covers a failed write or save when the key is already live** - `src/services/branding.py:194`. The `is_live` branch protects the current logo, but no test reaches it with a live key.
  **Fix:** add a test where a parallel confirm saves first and the second one fails; the object must stay.

### Still open from the previous review
- [ ] Quoted `url('#g')` and `url(#g) red` are still dropped without telling the trainer (re-checked).
- [ ] Deactivation still does not clear the public branding cache, `src/services/admin.py:215`.
- [ ] An unreadable cache entry still raises, now `src/services/branding.py:244`.
- [ ] `src/core/ports.py:128` and `specs/api-designer-spec.md:820-821` are still behind the code.

### Positive Notes
- `element[:] = [...]` makes the sibling case linear: 0.51 s at 2 MiB, against more than 550 s before.
- Functions in attributes are now allowlisted, so `image-set`, `cross-fade`, `src` and `var` are all removed, while colours and transforms are kept.
- The cleanup checks the live key under a row lock and keeps the object when the database cannot answer.
- The original error survives a failed cleanup for `SQLAlchemyError`, and a test covers it.

## Verification Evidence
- `uv run pytest -q --cov=src`: 1047 passed, 1 warning; total coverage 99%, `core/svg.py` 98%, `services/branding.py` 94%, `services/storage_calls.py` 100%.
- `ruff check .` passed; `ruff format --check .` 233 files formatted; `mypy .` no issues in 229 files; `git diff --check` clean before this section was added.
- Also linear or rejected at about 2 MiB: deep nesting (0.18 s, rejected), 180 000 attributes (0.15 s), a long colour function (0.01 s).
- Timings came from scratch scripts. The race and `OSError` findings came from a temporary test file, which was removed. No source or test file was changed.
- `pip-audit` was not re-run.
- DoD "no uncommitted changes" is not met: the change is uncommitted.

---

# P4 Tasks 8-10 third review: namespace URI cap, per-attempt logo keys, `OSError` cleanup (uncommitted on `ddcf9e8`, worktree `epic-01-p4-part3`) — 2026-12-28

## Summary
All four findings of the previous re-review are fixed and tested, and all gates pass. No critical or major issue remains. Three new minor issues and three carried-over ones do not block the merge.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- None.

### Minor (Consider)
- [ ] **An overlapping confirm can report a failure although the logo was saved** - `src/services/branding.py:216-233`. The confirm that finishes first deletes the upload. A second confirm of the same upload that is still in its checks then finds nothing and returns `404 NOT_FOUND` (deleted before `describe`) or `422 UPLOAD_REJECTED` (deleted before `read`). Reproduced; the saved logo was live in every case. A double click is enough to cause it. No data is lost, and repeating the confirm returns `200`.
  **Fix:** when the upload is missing, re-read the profile and return its view if `logo_key` starts with `upload_stem`. Also report a `None` from `read` as not found, not as a rejected file.
- [ ] **One SVG can use about 190 MB while it is parsed** - `src/core/svg.py:20`, `src/services/branding.py:294`. With a 256 character URI and a different name on every attribute, a 2 MiB file added 190 MB of peak memory (156 MB with different element names, 50 MB for plain `<rect/>`). Time stays at 0.5 s. The default thread pool allows 40 such parses at once, which would be up to about 7.6 GB (calculated, not tested).
  **Fix:** pass a small dedicated `CapacityLimiter` to `to_thread.run_sync`.
- [ ] **Nested `<use>` references can expand exponentially in the viewer** - `src/core/svg.py:92-94`. A 1.6 kB file with 29 levels of doubled `<use href="#...">` passes unchanged and describes about 2^29 shapes. It costs the server nothing, but could stall a browser that shows the logo on the public page (browser behaviour not tested).
  **Fix:** cap the number of `use` elements, or remove a `use` whose target contains another `use`.

### Still open from the earlier reviews
- [ ] Quoted `url('#g')` and `url(#g) red` are still dropped without telling the trainer, `src/core/svg.py:102`.
- [ ] An unreadable cache entry still makes the public endpoint fail until it expires, `src/services/branding.py:256`. Now reproduced: `TypeError` for changed fields, `JSONDecodeError` for invalid JSON.
- [ ] `src/core/ports.py:128` still says file bytes never pass through the API, and `specs/api-designer-spec.md:820-821` still omits `409 INVALID_STATE_TRANSITION` and `NOT_AVAILABLE`.

### Closed without a code change
- Deactivation does not clear the public branding cache: the plan accepts this bound explicitly (P4-D10, stale up to 5 min). The earlier finding is withdrawn.

### Checked, not counted
- A timed-out write that reaches the store after the cleanup delete still leaves an unreferenced object. The request cannot prevent this; it belongs to the object purge (OI-03.1).
- A commit that succeeds but reports an error is safe: the cleanup sees the live key and keeps the object.

### Positive Notes
- The URI is rejected at its declaration, before the parser copies it, and drawing tool namespaces still pass.
- A key per attempt removes the race by design: a failed attempt can only delete its own object.
- The new tests interleave two real confirms, and cover both failure orders and the case where both succeed.
- `OSError` is handled in the save and in the cleanup, and the original error survives.

## Verification Evidence
- `uv run pytest -q --cov=src`: 1054 passed, 1 warning (JWT test key length); total coverage 99%, `core/svg.py` 98%, `services/branding.py` 94%, `services/storage_calls.py` and `repositories/branding.py` 100%.
- `ruff check .` passed; `ruff format --check .` 233 files formatted; `mypy .` no issues in 229 files; `git diff --check` clean before this section was added.
- Sanitiser at about 2 MiB: 257 character URI rejected in under 0.01 s; 256 character URI 0.23 to 0.49 s; many prefixes on one element 0.11 s; a namespace declared on every element 0.08 s.
- Timings came from a scratch script. The overlap and cache findings came from a temporary test file, which was removed. No source or test file was changed.
- `pip-audit` was not re-run.
- DoD "no uncommitted changes" is not met: the change is uncommitted.

---

# P4 Tasks 8-10 fourth review: overlapping confirms, SVG parse limit, nested `use`, unreadable cache (uncommitted on `ddcf9e8`, worktree `epic-01-p4-part3`) — 2026-12-28

## Summary
Three of the four fixes are complete: overlapping confirms, the parallel parse limit and the unreadable cache entry. The nested `use` fix works for `use`, but the same expansion is still possible through `mask` and `clip-path`. All gates pass. No critical or major issue; nothing here blocks the merge.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- None.

### Minor (Consider)
- [ ] **Exponential expansion is still possible through `mask` and `clip-path`** - `src/core/svg.py:91-110`. Only `href` on `use` is checked. A 2.1 kB file with 29 levels of `<mask>`, each holding two `<rect mask="url(#next)"/>`, passes with all 59 references kept; the same works with `clipPath` (2.6 kB). One level of `use` is not bounded either: a 2 MB file with 66 878 `use` elements pointing at a group of 60 000 paths passes and describes about 4 x 10^9 shapes. The server is not affected (0.3 s or less). The risk is a stalled browser on the public page; no browser was available to test it.
  **Fix:** check all references together, because a mask can hold a `use` whose target is itself masked (also passes unchanged). Build one graph from `href`, `mask`, `clip-path` and `url(#...)` values to their target ids, reject cycles, and reject the file if the total number of expanded elements exceeds a fixed limit. Compute that total once per id, so the check stays linear. Rules per attribute leave mixed chains open.
- [x] **A database error in the new re-read replaces the original error** - `src/services/branding.py:138-143`. If `_published_view` raises `SQLAlchemyError` or `OSError`, the caller gets a 500 instead of the 404, 422 or 502 that was about to be reported. `_discard_unreferenced` already guards against this. Found by reading, not reproduced.
  **Fix:** catch both in `_published_view`, log, and return `None`.

### Still open from the earlier reviews
- [ ] Quoted `url('#g')` and `url(#g) red` are dropped without telling the trainer, `src/core/svg.py:128`. The new rule also removes nested `use` elements silently, so a valid logo can lose shapes.
- [ ] `src/core/ports.py` (`ObjectStorage` docstring) still says file bytes never pass through the API, and the branding status codes in `specs/api-designer-spec.md` still omit `409 INVALID_STATE_TRANSITION` and `NOT_AVAILABLE`.

### Closed from the third review
- Overlapping confirm reported as a failure: fixed, tested for an overtake at `describe`, `scan` and `read`. A missing object at `read` is now `404`, not `422`.
- Memory of parallel SVG parsing: fixed. Eight parallel calls ran at most two at a time, also in a second event loop. The limit is per process.
- Exponential nesting through `use`: fixed for `use` (direct, self, deep, duplicate id, `href` and `xlink:href` together).
- Unreadable cache entry: fixed for invalid JSON, other fields and non-objects.

### Positive Notes
- The re-read happens only on the failure path, so a normal confirm costs no extra query.
- The upload is deleted only after the commit, so the re-read sees the saved logo.
- The parse limiter is separate from the default thread pool, so waiting SVGs do not block other thread work.

## Verification Evidence
- `uv run pytest -q --cov=src`: 1066 passed, 1 warning (JWT test key length); total coverage 99%, `core/svg.py`, `services/storage_calls.py` and `repositories/branding.py` 100%, `services/branding.py` 95%.
- `ruff check .` passed; `ruff format --check .` 233 files formatted; `mypy .` no issues in 229 files; `git diff --check` clean before this section was added.
- Sanitiser at about 1.5 to 2 MiB: at most 0.92 s and 145 MB process peak over six shapes; 280 000 nested groups were rejected cleanly.
- Probes were scratch scripts outside the repository. No source or test file was changed. `pip-audit` was not re-run.
- DoD "no uncommitted changes" is not met: the change is uncommitted.

---

# P4 Tasks 8-10 fifth review: SVG reference expansion and cycles, confirm re-read (uncommitted on `ddcf9e8`, worktree `epic-01-p4-part3`) — 2026-12-28

## Summary
The confirm re-read is fixed. Cycles and the reported `mask`, `clip-path`, mixed and `use` fan-out cases are now rejected, and all gates pass. The expansion limit can still be bypassed in two ways, and both stalled a real Chrome. They should be fixed before merge, because any trainer can publish such a logo to visitors of the public page.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- [x] **`mask="inherit"` and `clip-path="inherit"` bypass the expansion limit** - `src/core/svg.py:157-165,173-179`. Any value without `(` passes `_is_safe_attribute`, and `_references` counts only `href` and `url(#...)`. An element with `inherit` applies its parent's mask again, at no counted cost. A 2.7 kB file with 29 levels of `<g mask="url(#next)">` holding two `<rect mask="inherit"/>` passes with all 58 `inherit` values kept (3.4 kB for `clip-path`). In headless Chrome the `mask` form took 11 s at 10 levels, 30 s at 11 and over 70 s at 12 (2.2 kB). The 11 level file without `inherit` took 3.3 s, which is the start-up time.
  **Fix:** for `mask` and `clip-path`, accept only a local `url(#id)` or `none`. An allowlist also covers spellings such as `INHERIT` and `inherit/**/`. Add both chains to `test__sanitise_svg__bounds_reference_expansion`, and make its `_drawn_elements` helper count `inherit`, or it will not see them.
- [x] **The limit counts elements, not the size of what they draw** - `src/core/svg.py:149-154`. A path costs 1 whether it has 2 segments or 250 000. A 1.8 MB file with one 1 MB path and 49 000 `use` elements passes, which is about 49 GB of path data once expanded. A 1 MB `text` behaves the same in the sanitiser. In headless Chrome a 0.5 MB path took 14.5 s with 200 `use` elements, 54 s with 800 and over 70 s with 2 400.
  **Fix:** add the length of `d`, `points` and text content to each element's cost, with a separate limit on expanded characters. By the timings above, 10 MB is roughly 1 s in Chrome. Add a test with one large path and many `use` elements.

### Minor (Consider)
- [ ] **Gradient stops count as drawn elements, so a gradient-heavy logo can be refused** - `src/core/svg.py:157-165`. 5 000 paths sharing one gradient of 20 stops (110 kB) is rejected as "expands too far", and the trainer sees only `422 UPLOAD_REJECTED`. Such a file is unusual for a logo.
  **Fix:** count a `fill` or `stroke` reference as 1, but keep following it for cycles.

### Still open from the earlier reviews
- [ ] Quoted `url('#g')` and `url(#g) red`, and a `use` of a target that contains a `use`, are dropped without telling the trainer. Now that expansion is computed, `_drop_nested_uses` could be removed once the two Major items are fixed: cheap nested `use` would be kept and expensive ones rejected.
- [ ] `src/core/ports.py:128` still says file bytes never pass through the API, and `specs/api-designer-spec.md:821` still omits `409 INVALID_STATE_TRANSITION` and `NOT_AVAILABLE`.

### Closed from the fourth review
- Database error in the re-read: fixed. `SQLAlchemyError` and `OSError` are logged and the original 404, 422 or 502 is kept; six test cases cover it.
- Chains and cycles through `mask`, `clip-path` and mixed references, and `use` fan-out: fixed for `url(#...)` and `href`. The remaining gaps are the two Major items.

### Positive Notes
- The walk is iterative and linear: at most 0.65 s over 14 shapes up to 2 MB, including a chain of 30 000 masks and 45 000 duplicate ids with 45 000 references.
- The cycle check is sound: an entered node without a cost is always on the current path, so shared references are not mistaken for cycles.
- Duplicate ids cost as much as the largest match, so they cannot hide an expensive target.
- The re-read logs only the trainer id and the error type.

## Verification Evidence
- `uv run pytest -q`: 1081 passed, 1 warning (JWT test key length). Coverage was not measured.
- `ruff check .` passed; `ruff format --check .` 233 files formatted; `mypy src tests` no issues in 229 files; `git diff --check` clean before this section was added.
- Browser timings: installed Windows Chrome, headless, `--disable-gpu`, throwaway profile, one run each, about 3.3 s of it start-up. Files were opened directly, not through `<img>`; the `clip-path` and `text` forms were not timed.
- Probes were scratch files outside the repository. No source or test file was changed. `pip-audit` was not re-run.
- DoD "no uncommitted changes" is not met: the change is uncommitted.

---

# P4 Tasks 8-10 sixth review: `mask`/`clip-path` allowlist, expanded character limit (uncommitted on `ddcf9e8`, worktree `epic-01-p4-part3`) — 2026-12-28

## Summary
Both Major items of the fifth review are fixed and tested, and all gates pass. Two other ways to stall a visitor's browser remain: dashed strokes and inherited gradients. Both pass the sanitiser and were reproduced in Chrome, including through `<img>`. Fix them before merge.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- [x] **A tiny dash pattern makes the browser generate huge geometry** - `src/core/svg.py:39,121-165`. The cost of `stroke-dasharray` depends on path length divided by dash length, which neither limit sees. A 21 kB file with 1 000 `<path d="M0 0H1000"/>` under `stroke-dasharray=".001"` passes and took 8.8 s in headless Chrome (9.2 s through `<img>`). The same file with `4 2` took 0.4 s. 100 paths took 1.4 s, so time grows with the number of paths, and the element limit allows about 100 000. A 16 kB file with one dashed path and 1 000 `use` elements took 8.6 s.
  **Fix:** remove `stroke-dasharray` and `stroke-dashoffset` from `_ATTRIBUTES`. Trade-off: dashed lines become solid. To keep them, reject a file that has `stroke-dasharray` and draws more than about 100 elements. A minimum dash length is not enough, because the path can be made longer instead.
- [x] **Inherited values are counted once but applied to every child** - `src/core/svg.py:168-183`. `fill="url(#g)"` on a group costs one gradient, although each child draws with it. With 5 000 stops and 5 000 shapes, the direct form is rejected, but the group form passes. With 20 000 stops and 20 000 shapes (1.3 MB) Chrome exited after 12 to 14 s without producing an image, and through `<img>` it was still running at 40 s. A 400 kB `stroke-dasharray` on a group of 20 000 paths (800 kB) was also still running at 40 s. Each part alone took about 0.5 s.
  **Fix:** cap the size of one gradient (about 100 stops) and, if it is kept, of one `stroke-dasharray` value (about 100 characters). Following inheritance through parents is not enough, because a `use` target also inherits from the `use`. With the cap, 100 000 elements give at most 10 million stops; 25 million took 2.0 s.

### Minor (Consider)
- [x] **The tests cannot see either gap** - `tests/unit/test_svg.py:301-351`. `_drawn_characters` counts only `d`, `points` and text, and `_applied` resolves `inherit` only for `mask` and `clip-path`. Add cases for a dash pattern on many paths, a large gradient on a group, and a large gradient on a `use` whose target is a group.

### Still open from the earlier reviews
- [ ] Gradient stops still count for each direct reference, so a gradient-heavy logo can be refused. With the gradient cap above, a `fill` or `stroke` reference can cost 1, which closes this item too.
- [ ] Quoted `url('#g')`, `url(#g) red` and nested `use` elements are still dropped without telling the trainer. The new allowlist does the same to a quoted `mask` or `clip-path`, so the shape is drawn unmasked.
- [ ] `src/core/ports.py:128` still says file bytes never pass through the API, and `specs/api-designer-spec.md:821` still omits `409 INVALID_STATE_TRANSITION` and `NOT_AVAILABLE`.

### Closed from the fifth review
- `inherit` on `mask` and `clip-path`: fixed. Only `url(#id)` and `none` are accepted, and tests cover four spellings and forms.
- Large path, points or text reused by many `use` elements: fixed, with five test cases and one that keeps a normal logo.

### Positive Notes
- The 10 million character limit is well chosen: files just under it took 0.7 s (path), 0.6 s (points) and 1.8 s (text) in Chrome.
- Both counts share one iterative walk, so the sanitiser stayed at 0.2 s or less on every probe, up to 1.35 MB.
- The allowlist for `mask` and `clip-path` covers unknown spellings without listing them.

### Checked, not counted
- 30 000 shapes sharing one mask (1.35 MB) took 3.9 s in Chrome. The cost is linear and bounded by the element limit.

## Verification Evidence
- `uv run pytest -q`: 1091 passed, 1 warning (JWT test key length). Coverage was not measured.
- `ruff check .` passed; `ruff format --check .` 233 files formatted; `mypy src tests` no issues in 229 files; `git diff --check` clean before this section was added.
- Browser timings: installed Windows Chrome, headless, `--disable-gpu`, throwaway profile, 40 s limit, about 0.5 s of it start-up. Mostly one run each. The proposed caps are derived from these timings and were not prototyped.
- Probes were scratch files outside the repository. No source or test file was changed. `pip-audit` was not re-run.
- DoD "no uncommitted changes" is not met: the change is uncommitted.

---

# P4 Tasks 8-10 seventh review: dash attributes removed, gradients capped at 100 stops (uncommitted on `ddcf9e8`, worktree `epic-01-p4-part3`) — 2026-12-28

## Summary
Both Major items of the sixth review are fixed as proposed and tested, and all gates pass. The two shared limits are still too high: accepted files can stall Chrome through `<img>` with wide strokes or many large gradient fills. The wide-stroke case hangs with one path and no references. Fix both before merge.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- [x] **A long path with a wide stroke hangs the browser** - `src/core/svg.py:24-26,169`. The 10 million character limit was measured on thin or filled paths. With `stroke-width="90"`, one 500 kB path did not finish in 40 s; at width 1, a 1 MB path took no measurable time. One path of 100 kB was also free, 200 kB took about 3 s. Reuse makes the upload small: a 38 kB file that draws 4 million characters took about 15 s, and a 92 kB file that draws 9 million timed out at widths 10 and 90.
  **Fix:** add a limit on `d` and `points` of one element, and lower `_MAX_DRAWN_CHARACTERS` to about 1 million. The total alone is not enough: 1 million characters took no measurable time as 100 paths of 10 kB, about 4 s as 20 paths of 50 kB, and timed out as one path. A per-element limit of about 25 000 fits these numbers and the existing "detailed path" test (20 kB), but was not timed itself. Trade-off: logos with a very long traced path are refused. Correct the comment on lines 24-25 too.
- [x] **100 000 drawn elements is too many when each paints a large area with a gradient** - `src/core/svg.py:22-23`. A 28 kB file with 90 000 large shapes filled from a group's gradient took 15 to 16 s. The stop cap is not the cause: with 2 stops it still took about 12 s. The same shapes in a plain colour took no measurable time.
  **Fix:** lower `_MAX_DRAWN_ELEMENTS` to 10 000. The same file with 10 000 shapes took no measurable time, 20 000 about 2 s and 40 000 about 5 to 6 s. Do this together with the first Minor item, or more gradient logos will be refused.

### Minor (Consider)
- [x] **A direct gradient reference still costs all its stops, although the cap now bounds it** - `src/core/svg.py:181-189`. 10 000 `<rect fill="url(#a)"/>` with a 10-stop gradient are rejected, and so are 1 100 with 100 stops; the same fill set on the group is accepted. At a limit of 10 000 elements, about 100 shapes with a 100-stop gradient would be refused.
  **Fix:** count a `fill` or `stroke` reference as 1, but keep following it for cycles.
- [ ] **The tests cannot see either Major item** - `tests/unit/test_svg.py:26-30`. The ceilings of 1 million elements and 50 million characters are above the values that hang Chrome. Lower them with the limits, and add a single long path, a reused long path and many shapes under a group gradient.
- [ ] **Dashed lines become solid without telling the trainer** - `src/core/svg.py:37`. This is the accepted trade-off of the sixth review, but the API does not say so. Document it next to the SVG rules in `specs/api-designer-spec.md:820`.

### Design note
This is the third review in a row that found a new way to make an accepted SVG slow. Static limits only cover the costs someone has thought of. Converting the logo to PNG at confirm time, in a separate process with a time and memory limit, would remove this class of problem for visitors. It adds a rendering dependency and loses vector scaling, so it needs a product decision. The limits above are enough for the cases measured here.

### Still open from the earlier reviews
- [ ] Quoted `url('#g')`, `url(#g) red` and nested `use` elements are still dropped without telling the trainer.
- [ ] `src/core/ports.py:128` still says file bytes never pass through the API, and `specs/api-designer-spec.md:821` still omits `409 INVALID_STATE_TRANSITION` and `NOT_AVAILABLE`.

### Closed from the sixth review
- Tiny dash patterns and long inherited dash lists: fixed. Both attributes are removed, also when written in upper case or in `style`.
- Large inherited gradients: fixed. More than 100 children in one gradient is rejected; stops hidden in a nested `<g>` are accepted, but SVG uses only direct `stop` children.
- Test gaps for both: closed. The new helper follows paint inherited from parents and from `use`.

### Positive Notes
- Removing the dash attributes closes that class of problem completely, with less code than a limit.
- The stop cap works: at 90 000 shapes, going from 2 to 100 stops adds about 4 s, not a multiple.
- The cap has tests on both sides of the limit, and disallowed children are dropped before counting.

### Checked, not counted
- 1 million and 9 million characters of stroked text at `font-size="400"`, and 30 000 half-transparent groups: at most about 1 s.

## Verification Evidence
- `uv run pytest -q`: 1107 passed, 1 warning (JWT test key length). Coverage was not measured.
- `ruff check .` passed; `ruff format --check .` 233 files formatted; `mypy src tests` no issues in 229 files; `git diff --check` clean before this section was added.
- Browser timings: installed Windows Chrome, headless, `--disable-gpu`, throwaway profiles, through `<img>`, 40 s limit. Times above exclude about 3.3 s of start-up. The 10 000 to 90 000 shape and 1 to 9 million character cases ran at least twice with similar results; the single-path and per-path-size cases mostly ran once. With GPU rendering the numbers may differ.
- The proposed limits come from these timings and were not prototyped.
- Probes were scratch files outside the repository. No source or test file was changed. `pip-audit` was not re-run.
- DoD "no uncommitted changes" is not met: the change is uncommitted.

---

# P4 Tasks 8-10 eighth review: 25 000 characters per path, 1 million characters, 10 000 elements, gradient reference costs 1 (uncommitted on `ddcf9e8`, worktree `epic-01-p4-part3`) — 2026-12-28

## Summary
Both Major items of the seventh review are fixed, and all gates pass. No accepted probe hung Chrome: the worst cost about 2 s at 200 px and about 11 s at 800 px. No Critical or Major issues, 4 Minor.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- None.

### Minor (Consider)
- [ ] **A reused wide stroke still takes seconds** - `src/core/svg.py:25`. A 26 kB file with one 25 000 character path, drawn 39 times by `use` at `stroke-width="90"`, took about 2 s above start-up at 200 px, with and without GPU. At 800 px it took 2 to 5 s without GPU and 6 to 7 s with it. 20 uses took no measurable time.
  **Fix:** lower `_MAX_DRAWN_CHARACTERS` to 500 000. Trade-off: the existing "detailed path" test draws 20 kB 21 times (about 424 000 characters), so it still fits, but with little room. Accepting the present cost is also reasonable, because it is bounded.
- [ ] **The seventh review's estimate for 10 000 gradient shapes was too low for large images** - `src/core/svg.py:23`. 9 800 full-size shapes under a group gradient took 4 to 11 s above start-up at 800 px without GPU. 3 300 shapes sharing a mask took about 4.5 s, and 1 950 with a gradient and a mask took 6 to 7 s. All took no measurable time at 200 px, and at most 0.1 s with GPU at 800 px.
  **Fix:** none needed if logos are shown small. State the intended display size next to the SVG rules in `specs/api-designer-spec.md:820`. If large display is expected, 2 500 shapes with gradient fill and stroke took no measurable time.
- [ ] **A refused SVG leaves no reason anywhere** - `src/services/branding.py:330`. `_checked` turns every `UnsafeSvgError` into `None`, so neither the trainer nor the log shows which limit was hit. This matters more now: a traced logo with one path over 25 000 characters is harmless and is refused.
  **Fix:** log the exception message with the trainer id. The messages are fixed strings, so no file content is logged. Consider returning the reason in the 422 response too.
- [ ] **The general test ceilings are far above the real limits** - `tests/unit/test_svg.py:28,31`. They are 1 million elements and 50 million characters, and the seventh review showed files below them that hang Chrome. The new boundary tests pin the exact limits, so this is a clarity problem, not a coverage gap.
  **Fix:** lower them to 10 000 and 1 million.

### Still open from the earlier reviews
- [ ] Removed dash attributes are not documented in `specs/api-designer-spec.md:820`.
- [ ] Quoted `url('#g')`, `url(#g) red` and nested `use` elements are still dropped without telling the trainer.
- [ ] `src/core/ports.py:126` still says file bytes never pass through the API, and `specs/api-designer-spec.md:821` still omits `409 INVALID_STATE_TRANSITION` and `NOT_AVAILABLE`.
- The design note on converting logos to PNG still applies: static limits bound only the costs that were measured.

### Closed from the seventh review
- Long path with a wide stroke: fixed. One path of 25 000 characters took no measurable time with lines, curves or short steps.
- 100 000 drawn elements: lowered to 10 000. See the second Minor item for what remains.
- Gradient reference cost: fixed. 4 990 shapes with a direct gradient fill are accepted.

### Positive Notes
- An id shared by a gradient and another element is charged in full, so the cheaper gradient cost cannot be used to hide a large group. A test covers it.
- Gradient references are still followed, so cycles are rejected, also through `fill` inside a stop.
- The element, total character and per-path limits have tests on both sides of the boundary.
- A chain of 2 400 gradients used by 2 400 shapes took about 1.3 s, so the lower gradient cost did not open a new problem.

## Verification Evidence
- `uv run pytest -q`: 1114 passed, 1 warning (JWT test key length). Coverage was not measured.
- `ruff check .` passed; `ruff format --check .` 233 files formatted; `mypy src tests` no issues in 229 files; `git diff --check` clean before this section was added.
- Sanitiser speed: 0.73 s for a 2 MB file of 280 000 elements (rejected), 0.05 s or less on the accepted probes.
- Browser timings: installed Windows Chrome, headless, throwaway profiles, through `<img>`, 40 s limit. Times exclude about 3.3 s of start-up, which may hide short work. The slowest cases ran two or more times and varied between runs; several others ran once. The 500 000 character limit was not prototyped.
- Probes were scratch files outside the repository. No source or test file was changed. `pip-audit` was not re-run.
- DoD "no uncommitted changes" is not met: the change is uncommitted.

---

# P4 Tasks 8-10 ninth review: full re-check, no code changes since the eighth review except the test ceilings (uncommitted on `ddcf9e8`, worktree `epic-01-p4-part3`) — 2026-12-28

## Summary
All gates pass and no Critical or Major issue was found. The SVG limits, tenant isolation, locking and publish cleanup hold up on a full read. Two new Minor issues were found outside the SVG limits, and five are carried over. None blocks a commit.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- None.

### Minor (Consider)
- [ ] **PNG and WebP logos have no limit on pixel dimensions** - `src/services/branding.py:324-326`, `src/core/images.py:4`. Only the byte size and the magic bytes are checked. A 1.56 MB PNG of 20 000 x 20 000 pixels is accepted, and decodes to about 1.6 GB of RGBA. Shown through `<img>` at 200 px, it added about 2.5 to 3.5 s in headless Chrome; 16 000 x 16 000 added about 1 s and 10 000 x 10 000 nothing measurable. Browser memory and mobile devices were not measured. WebP was not tested.
  **Fix:** read width and height from the PNG `IHDR` and the WebP header, and reject above a fixed limit, for example 4 096 per side. Truncated headers must be rejected too; the present test fixtures are not real images and would need replacing. Avatars share `matches_magic` and have the same gap.
- [ ] **Text after a removed element is lost** - `src/core/svg.py:101`. `<text>Acme <a href="...">Tennis</a> Club</text>` is published as `<text>Acme </text>`. Losing the link content is expected, but " Club" belongs to the allowed `<text>` and is stored as the `tail` of the removed child. The same applies at line 120. This is content loss, not a security issue.
  **Fix:** append the tail of each removed child to the previous kept sibling's tail, or to the parent's text. Collect the parts and join them once, so that many removed siblings stay linear.

### Still open from the earlier reviews
- [ ] A refused SVG leaves no reason in the log or the response, `src/services/branding.py:330`.
- [ ] Quoted `url('#g')`, `url(#g) red`, `style=` and nested `use` are dropped without telling the trainer (re-checked).
- [ ] `src/core/ports.py:128` still says file bytes never pass through the API.
- [ ] `specs/api-designer-spec.md:820-821` omits the SVG limits, the removed dash attributes, the intended display size, `409 INVALID_STATE_TRANSITION` and `NOT_AVAILABLE`.
- [ ] A reused wide stroke can still take seconds at large sizes, `src/core/svg.py:25`. Bounded, and reasonable to accept.
- `src/services/branding.py` has 352 lines against a guide of about 300, as `verify-report.md` notes.

### Closed from the eighth review
- General test ceilings: now 10 000 elements and 1 000 000 characters, equal to the limits in `src/core/svg.py`.

### Positive Notes
- Each publish attempt has its own key, so a failed attempt cannot delete another attempt's object.
- Object keys are matched against the caller's own prefix, with service and route tests for two tenants.
- Erasure clears all branding fields and the public cache key.
- The public slug rule matches the admin provisioning rule (60 characters, same pattern).

## Verification Evidence
- `uv run pytest -q`: 1114 passed, 1 warning (JWT test key length). Coverage was not measured.
- `ruff check .` passed; `ruff format --check .` 233 files formatted; `mypy src tests` no issues in 229 files; `git diff --check` clean before this section was added.
- Browser timings: installed Windows Chrome, headless, `--disable-gpu`, throwaway profiles, two runs per size, compared with a 1 000 x 1 000 PNG (3.4 to 3.6 s including start-up). SVG browser timings were not repeated.
- Probes were scratch files outside the repository. No source or test file was changed.
- DoD "no uncommitted changes" is not met: the change is uncommitted.

---

# P4 Tasks 8-10 tenth review: 4 096 px logo sides, text after removed SVG elements (uncommitted on `ddcf9e8`, worktree `epic-01-p4-part3`) — 2026-12-28

## Summary
Both Minor findings of the ninth review are fixed correctly and no `xfail` marker remains in `tests/`. All gates pass. No Critical or Major issue was found. One new Minor issue concerns animated logos; the others are small or carried over. None blocks a commit.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- None.

### Minor (Consider)
- [ ] **The side limit does not bound animated logos** - `src/services/branding.py:336-340`. Only the canvas size is checked, not the number of frames. A generated animated PNG of 4 096 x 4 096 with 992 frames is 2 096 157 bytes and passes `_is_acceptable_raster`. Each frame is 16.8 million pixels for the viewer to process. The effect in a browser was not measured. By reading, animated WebP passes in the same way.
  **Fix:** if logos are meant to be static, reject a PNG with an `acTL` chunk before `IDAT` and a WebP whose `VP8X` flags have the animation bit (`data[20] & 0x02`).
- [ ] **Avatars have no pixel limit** - `src/services/avatars.py:100-102`. This is the gap now closed for logos, with a 5 MiB cap, and it predates this change. `StoredObject.head` is only promised to be long enough for the magic number, and JPEG needs a scan for its size marker, so `pixel_size` cannot be reused as it is. Better as a separate task.
- [ ] **`MAX_LOGO_SIDE` is public but used only in its own module** - `src/services/branding.py:29`. Rename to `_MAX_LOGO_SIDE`; `MAX_LOGO_BYTES` is imported by the schemas and stays public.
- [ ] **`test__branding__confirm_logo_limits_each_side` handles both outcomes in one `try`/`except`** - `tests/integration/test_branding_service.py:199`. It does fail when the limit is wrong, but separate accepted and rejected tests would read more clearly. `_png` and `_webp_header` (lines 51 and 65) also sit between tests; they must stay above the parametrisation, so move them above the first test.

### Still open from the earlier reviews
- [ ] A refused logo leaves no reason in the log or the response, `src/services/branding.py:326-340`. This now covers the pixel limit too: a trainer with a 5 000 px logo sees only "The uploaded file was rejected."
- [ ] `specs/api-designer-spec.md:820-821` omits the 4 096 px limit, as well as the SVG limits, the removed dash attributes, the intended display size, `409 INVALID_STATE_TRANSITION` and `NOT_AVAILABLE`.
- [ ] `src/core/ports.py:128` still says file bytes never pass through the API.
- [ ] Quoted `url('#g')`, `url(#g) red`, `style=` and nested `use` are dropped without telling the trainer (not re-checked).
- [ ] A reused wide stroke can still take seconds at large sizes, `src/core/svg.py:25`. Bounded, and reasonable to accept.
- `src/services/branding.py` has 361 lines against a guide of about 300.

### Closed from the ninth review
- PNG and WebP logo dimensions: limited to 4 096 per side; unreadable, truncated and zero sizes are refused.
- Text after a removed element: kept in order, for both disallowed elements and dropped nested `use`.

### Positive Notes
- `_keep_children` serves both removal passes and joins text once, so it stays linear: 160 000 removed siblings took 0.10 s.
- The kept text still counts towards the 1 million character limit and is escaped on output.
- The size reader is a small pure function that needs no image library, and refuses what it cannot read.

## Verification Evidence
- `uv run pytest -q`: 1136 passed, 1 warning (JWT test key length). Coverage was not measured.
- `ruff check .` passed; `ruff format --check .` 234 files formatted; `mypy src tests` no issues in 230 files; `git diff --check` clean before this section was added.
- Header reader against real files: 68 WebP files (18 `VP8 `, 25 `VP8L`, 25 `VP8X`) matched the size reported by headless Chrome, and 595 PNG files matched `file`.
- Bypass attempts: six WebP files with a 1 x 1 `VP8X` canvas around a larger frame, and a PNG with two `IHDR` chunks, pass the size check but Chrome does not decode them. Other browsers were not tested.
- Five mutations of the new code in a scratch copy were each caught by the unit tests.
- Probes were scratch files outside the repository. No source or test file was changed.
- DoD "no uncommitted changes" is not met: the change is uncommitted.

---

# P4 Tasks 8-10 eleventh review: animated PNG and WebP logos refused (uncommitted on `ddcf9e8`, worktree `epic-01-p4-part3`) — 2026-12-28

## Summary
The Minor finding of the tenth review is fixed correctly and no `xfail` marker remains in `tests/`. All gates pass. No Critical or Major issue was found. One new Minor issue is a test gap; the others are carried over. None blocks a commit.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- None.

### Minor (Consider)
- [ ] **Two branches of `is_animated` are not covered by tests** - `src/core/images.py:28-50`. Two mutations of a scratch copy passed all 61 image and branding tests:
  - Without the `VP8X` check, byte 20 of an ordinary WebP is read as flags. In a lossless file that byte is always `0x2F`, which has the animation bit set, so every simple lossless WebP logo would be refused. No test runs a simple `VP8 ` or `VP8L` file through `is_animated` or `confirm_logo`.
  - Without the stop at `IDAT`, a still PNG with `acTL` after the image data would be refused.

  The present code handles both correctly. **Fix:** add unit tests for `is_animated` in `tests/unit/test_images.py`: simple lossless and lossy WebP, `acTL` after `IDAT`, and truncated data. The function has no unit tests now, only service tests.

### Still open from the earlier reviews
- [ ] A refused logo leaves no reason in the log or the response, `src/services/branding.py:326-340`. Animation is now one more such case.
- [ ] `specs/api-designer-spec.md:820-821` omits the refusal of animated logos, as well as the 4 096 px limit, the SVG limits, the removed dash attributes, the intended display size, `409 INVALID_STATE_TRANSITION` and `NOT_AVAILABLE`.
- [ ] `src/core/ports.py:128` still says file bytes never pass through the API.
- [ ] `MAX_LOGO_SIDE` is public but used only in its own module, `src/services/branding.py:29`.
- [ ] `test__branding__confirm_logo_limits_each_side` handles both outcomes in one `try`/`except`, and the image builders sit between tests, `tests/integration/test_branding_service.py`.
- [ ] Avatars have no pixel limit, and animated avatars are accepted, `src/services/avatars.py:100-102`. This predates the change; better as a separate task.
- [ ] Quoted `url('#g')`, `url(#g) red`, `style=` and nested `use` are dropped without telling the trainer (not re-checked).
- [ ] A reused wide stroke can still take seconds at large sizes, `src/core/svg.py:25` (not re-checked). Bounded, and reasonable to accept.
- `src/services/branding.py` has 361 lines against a guide of about 300.

### Closed from the tenth review
- Animated logos: a PNG with `acTL` before `IDAT` and a WebP with the animation flag are refused, and the upload is deleted.

### Positive Notes
- PNG chunks are walked by length, so the text `acTL` inside a comment is not mistaken for animation, and a long chunk before `acTL` does not hide it. Tests cover both.
- The docstring states that a PNG declaring a single frame is refused too.

### Checked, not counted
- The chunk walk runs on the event loop. The worst case, a 2 MB PNG made only of empty chunks, took 22 to 27 ms.

## Verification Evidence
- `uv run pytest -q`: 1142 passed, 1 warning (JWT test key length). Coverage was not measured.
- `ruff check .` passed; `ruff format --check .` 234 files formatted; `mypy src tests` no issues in 230 files; `git diff --check` clean before this section was added.
- Bypass attempts, using the `ImageDecoder` API of installed Windows Chrome (headless, throwaway profile). Ordinary animated PNG and WebP files report 2 frames. `acTL` after `IDAT`, no `acTL`, and `VP8 ` ahead of `VP8X` report 1 frame. `acTL` between two `IDAT` chunks, a cleared animation flag, no `VP8X`, and an unknown chunk ahead of `VP8X` are not decoded. Other browsers were not tested.
- Six mutations of `is_animated` in a scratch copy: four caught, two not (see the Minor item).
- Data cut at every length from 0 to 39 bytes raised no exception.
- Probes were scratch files outside the repository. No source or test file was changed.
- DoD "no uncommitted changes" is not met: the change is uncommitted.

---

# P4 Tasks 11-12 review: `CampSubmissionReader` port and stub, P4 specs and README (uncommitted on `53f56d2`, worktree `epic-01-p4-part4`) — 2026-12-28

## Summary
The code change is small, follows the plan and matches the existing `PurchaseGateway` wiring. The new logo limits and SVG rules agree with the code. All gates pass. No Critical issue. One Major documentation error (two spec rows made false by this change) and six Minor issues.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- [ ] **The spec now implies that `POST /me/players` honours `Idempotency-Key`** - `specs/api-designer-spec.md:19` ("ignored ... until then") and `:622` ("ignored until P4"). This change marks P4 as delivered, but no player route reads the header; only approve and deny do. A client that relies on it can send a retry that is not deduplicated by the key. `specs/MANIFEST.md:26` has the same "deferred to P4" wording. The plan still lists this as open question 3.
  **Fix:** state that the header is ignored on `POST /me/players` and not delivered in P4, in all three places.

### Minor (Consider)
- [ ] **`ObjectStorage` adapter rules do not cover avatars** - `src/core/ports.py:141-146`. The docstring says unvalidated bytes are under `uploads/`. Avatars are uploaded by the client directly to `avatars/{user_id}/` (`src/services/avatars.py:88`) and validated only at confirm. An adapter author who makes everything outside `uploads/` public would expose unconfirmed avatars. **Fix:** say that `avatars/` also holds unvalidated bytes until confirm, and how it must be served. The same applies to the `ObjectStorage` row in `specs/architect-architecture.md`.
- [ ] **Idempotency keys live longer than documented** - `specs/api-designer-spec.md:692`, `specs/architect-architecture.md:560`. `IdempotencyRepository.reserve` does not check age, and the purge runs once a day, so a key is replayed for 24 to about 48 h. This matters because the stored body can hold `parent_note`. **Fix:** write "at least 24 h, until the next nightly purge".
- [ ] **"Repeating a confirmed upload returns `200`" is true only while that logo is current** - `specs/api-designer-spec.md:821`. After another logo replaces it, the upload is already deleted and the repeat returns `404`. **Fix:** add the condition.
- [ ] **Status code lists are incomplete.** The branding table omits `403 PASSWORD_CHANGE_REQUIRED`, which other sections list. `GET /me/approvals` (`:691`) omits `401`, `403 PASSWORD_CHANGE_REQUIRED` and `422` (bad `status`, `limit` or `cursor`).
- [ ] **README worker table looks complete but is not** - `README.md:28-36`. It omits the crons `expire_impersonation_sessions` and `purge_erasure_ledger` and the five `send_*` jobs. It says jobs "email" people, but the worker uses `ConsoleEmailSender`. "Daily 03:30" is in the worker host's time zone, because `WorkerSettings` sets no `timezone`. **Fix:** add the missing jobs or title the table "P4 jobs", and note the console sender and time zone.
- [ ] **The production stub and the route delegation have no direct test.** Tests use `FakeCampSubmissionReader`; `UnavailableCampSubmissionReader` is never instantiated. The e2e case checks only the `502`, so it would also pass with the old inline `raise`. **Fix:** add a stub test to `tests/unit/test_stub_gateways.py` (`UnavailablePurchaseGateway` has none either) and assert `camp_reader.calls` in an e2e test.

### Closed from the earlier reviews
- The API spec now lists the 4 096 px limit, animation refusal, SVG limits, removed dash attributes, `409` and `502`.
- The `ObjectStorage` docstring no longer says that file bytes never pass through the API.

### Not re-checked
- The other open items of the eleventh review (tests of `is_animated`, refusal reasons, avatar pixel limits, module length) are outside this change.

### Positive Notes
- `register_from_camp` returns `NoReturn` and refuses even if a future reader accepts the id, so replacing the stub cannot open registration by accident. A test covers both cases.
- The ownership and data protection blocker for camp conversion is recorded in the architecture spec.
- The documented approval lock order matches `ApprovalService`.

## Verification Evidence
- `uv run pytest -q`: 1156 passed, 1 warning (JWT test key length).
- `ruff check .` passed; `ruff format --check .` 235 files formatted; `mypy src tests` no issues in 231 files; `git diff --check` clean before this section was added.
- SVG rules: 11 probe documents run through `sanitise_svg` behaved as documented (removed elements and attributes, colour functions, nested `use`, reference cycle, 100 and 101 stops, 25 001 path characters, nesting depth, wrong root, element limit). The namespace URI, DTD and 1 000 000 character limits were compared with the code only.
- Coverage and `pip-audit` (plan Task 12, Step 2) were not run.
- The probe was a scratch file outside the repository. No source or test file was changed.
- DoD "no uncommitted changes" is not met: the change is uncommitted.

---

# P4 Tasks 11-12 second review: fixes in the specs, README and `ObjectStorage` docstring (uncommitted on `53f56d2`, worktree `epic-01-p4-part4`) — 2026-12-28

## Summary
The Major finding and five of the six Minor findings of the previous review are fixed, and the new text agrees with the code. The missing tests for the camp stub and the route delegation remain open. No Critical or Major issue. Four Minor issues: one carried over, two spec lines that contradict the new storage rules, one gap in the generated OpenAPI.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- None.

### Minor (Consider)
- [ ] **Carried over: the production camp stub and the route delegation have no direct test** - `src/integrations/stub_gateways.py:41`, `tests/e2e/test_register.py:140`. No test instantiates `UnavailableCampSubmissionReader`, and the e2e case would also pass with the old inline `raise`. **Fix:** add a stub test to `tests/unit/test_stub_gateways.py` and assert `camp_reader.calls` in an e2e test.
- [ ] **The API conventions still say "File bytes never pass through this API"** - `specs/api-designer-spec.md:24`. The `ObjectStorage` docstring was corrected, but this line was its source. Logo confirm reads the object and writes the accepted bytes. **Fix:** "Clients never send file bytes to this API (presigned upload); logo confirm reads and publishes the object server-side".
- [ ] **`avatar_url` is still described as "presigned GET or CDN URL"** - `specs/api-designer-spec.md:177`. The new adapter rule allows only an expiring signed URL, because `avatars/` also holds unconfirmed uploads. A public CDN on that prefix would expose them. **Fix:** "expiring signed URL; clients must not store it".
- [ ] **The generated OpenAPI does not match the corrected status code lists** - `src/api/v1/me/approvals.py:39`, `src/api/v1/public/routes.py:67`. `GET /me/approvals` and `GET /public/trainers/{slug}/branding` do not declare `VALIDATION_ERROR`, so FastAPI publishes its default `HTTPValidationError` schema for `422` instead of `ErrorResponse`. The approval and branding routes also do not declare `PASSWORD_CHANGE_REQUIRED`. This predates the change. **Fix:** add the codes to `error_responses(...)`.

### Closed from the previous review
- `Idempotency-Key` on `POST /me/players`: all three places now say that it is ignored and was not delivered in P4.
- `ObjectStorage` docstring and architecture table: `avatars/` is described as unvalidated until confirm, with no public read.
- Key lifetime: "at least 24 h, until the next nightly purge (up to about 48 h)".
- Repeated logo confirm: `200` only while the logo is current, then `404`. The failed-delete case is described correctly.
- Status code lists for `GET /me/approvals` and the branding routes.
- README worker table: all 8 queued jobs and 4 crons are listed, with correct times, the console sender and the time zone (arq defaults to the system time zone).

### Positive Notes
- The adapter author now has the avatar exposure risk stated in the port itself, not only in the specs.
- The README says plainly that no email is delivered.

## Verification Evidence
- `uv run pytest -q`: 1156 passed, 1 warning (JWT test key length).
- `ruff check .` passed; `ruff format --check .` 235 files formatted; `mypy src tests` no issues in 231 files; `git diff --check` clean before this section was added.
- The production camp stub, called directly in a scratch probe, raised `NOT_AVAILABLE`.
- The OpenAPI finding was confirmed from the schema that `create_app` generates.
- The README table was compared with `src/jobs/worker.py`, `src/jobs/identity_jobs.py` and the enqueue sites.
- Not run: coverage and `pip-audit` (plan Task 12, Step 2). The SVG rules were not probed again; their code did not change.
- No source or test file was changed by this review.
- DoD "no uncommitted changes" is not met: the change is uncommitted.

---

# P4 Tasks 11-12 third review: camp stub tests, spec wording, OpenAPI error codes (uncommitted on `53f56d2`, worktree `epic-01-p4-part4`) — 2026-12-28

## Summary
All four Minor findings of the second review are fixed. No Critical or Major issue. Three new Minor items: two OpenAPI gaps that predate this change, and one test readability point. None of them blocks the merge.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- None.

### Minor (Consider)
- [ ] **The approval and trainer branding routes do not declare `429 RATE_LIMITED`** - `src/api/v1/me/approvals.py:21`, `src/api/v1/trainer/branding.py:24`. `get_principal` applies the 300/min limit to every authenticated request (`src/api/deps.py:136`), so these routes can return `429`. Most other authenticated routes have the same gap. The spec states the limit once, in its conventions table, so only the generated schema is incomplete. **Fix:** add the code together with the next item.
- [ ] **Other routes still have the OpenAPI gap that was fixed here** - 21 operations publish FastAPI's default `HTTPValidationError` for `422`, for example `GET /me/players`, `GET /public/coaches/{coach_id}` and `GET /admin/users/{user_id}`. Most authenticated routes outside approvals and branding do not declare `PASSWORD_CHANGE_REQUIRED`. This predates the change and is outside its scope. **Fix:** in a separate task, add the shared codes in one place (for example a common tuple, or an OpenAPI hook), and extend `tests/e2e/test_openapi_error_codes.py` to loop over all paths instead of a fixed list.
- [ ] **A test parameter name does not match its values** - `tests/integration/test_registration_service.py:753`. `reader_error` takes `"unavailable"` or `"readable"`, and the test branches on the string. **Fix:** parametrise a boolean such as `is_readable`.

### Closed from the second review
- Camp stub: `test__camp_stub__refuses_every_submission` calls the production class. The e2e test asserts `camp_reader.calls`, so it would fail with the old inline `raise`.
- `specs/api-designer-spec.md:24` now says that clients never send file bytes and that logo confirm reads and publishes the object server-side. No old wording remains in the specs, README or `src`.
- `specs/api-designer-spec.md:177` now describes `avatar_url` as an expiring signed URL that clients must not store.
- OpenAPI: `GET /me/approvals` and `GET /public/trainers/{slug}/branding` use `ErrorResponse` for `422`. All seven approval and trainer branding operations list `PASSWORD_CHANGE_REQUIRED`.

### Positive Notes
- The OpenAPI tests check the generated schema, not the route constants.
- The fixes stay within the four findings.

## Verification Evidence
- `uv run pytest -q`: 1167 passed (11 more than in the second review), 1 warning (JWT test key length).
- `ruff check .` passed; `ruff format --check .` 236 files formatted; `mypy src tests` no issues in 232 files; `git diff --check` clean before this section was added.
- The OpenAPI findings come from a scratch probe over every path of the schema that `create_app` generates.
- That the e2e test fails with the old inline `raise` was concluded from the code, not from a mutation run.
- Not run: coverage and `pip-audit` (plan Task 12, Step 2).
- No source or test file was changed by this review.
- DoD "no uncommitted changes" is not met: the change is uncommitted.

---

# Epic-01 audit gap fixes review (uncommitted on `69c1fde`, worktree `epic-01-gaps`) — 2026-12-28

## Summary
The code follows the G-1..G-5 decisions in `specs/architect-architecture.md`, and all automated gates pass. No Critical issue. Two Major findings: three erasures that always fail block the nightly object sweep for everyone else, and the NFR-001/NFR-004 misses are recorded without figures or a cause. Seven Minor findings.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- [ ] **Three erasures that always fail stop the sweep for every later user** - `src/jobs/identity_jobs.py:231-264` (`sweep_erased_objects`). Each run starts from the oldest unpurged row and stops after 3 failures in a row. If the 3 oldest users always fail (for example, objects under a retention lock), no newer user is ever reached. Their late uploads, and objects whose immediate job was lost, stay in the store. Confirmed with a probe: 5 users, the 3 oldest failing, 5 runs, 0 users marked. It has no effect until an `ObjectStorage` adapter ships, but it defeats the GDPR guarantee of G-1. **Fix:** do not let the same rows lead every run, for example store `last_purge_attempt_at` and order by it (`NULLS FIRST`). Test with 3 permanently failing users followed by a healthy one.
- [ ] **The NFR-001 and NFR-004 misses have no figures and no cause** - `specs/architect-architecture.md:594`. The spec only says "not met". `tests/load/README.md` and plan Task 10 ask for p95, hardware and worker count; none of them is in the repository. Two facts to start from:
  - NFR-001: one argon2 verify with the production parameters took 43 ms wall and 50 ms CPU here (14 logical CPUs, sequential calls). 50 RPS then needs about 2.5 cores, so hash cost alone does not explain the miss. Check worker count, contention between parallel hashes and k6 running on the same host.
  - NFR-004: `register.js` sends every request to one share link. `_create_account` locks that link row `FOR UPDATE` first (`src/services/registration.py:188`, `src/repositories/share_links.py:72`) and holds it until commit, so these registrations run one at a time. With 100 constant users, a mean latency of 400 ms already needs 250 registrations/s, which is at most 4 ms per locked transaction. More CPU cannot fix that. This comes from the code and arithmetic; the lock wait was not measured.

  **Fix:** record the figures, measure lock wait in `pg_stat_activity` during the run, then either shorten the locked section (lock the link after the user and profile inserts, keeping the trainer-then-link order) or have the product owner accept a different target.

### Minor (Consider)
- [ ] **The token purge can still deadlock with a revocation** - `src/repositories/refresh_tokens.py:69-90`. `SKIP LOCKED` covers the `SELECT`, but the following `UPDATE ... WHERE successor_id IN (...)` waits for locked predecessor rows. A password change or erasure that has locked an expired predecessor and then needs its successor closes the cycle. Reproduced on PostgreSQL 16 with the revocation split into two statements: `deadlock detected`, with the purge as the victim. PostgreSQL may also pick the user's request, which G-3 says is avoided. The window is very small. **Fix:** lock the predecessors with `SKIP LOCKED` too, and leave out any row whose predecessor could not be locked.
- [ ] **The comment on `successor_id` is wrong and the `UPDATE` is not tested** - `src/repositories/refresh_tokens.py:80`. It says `RESTRICT` is checked per row "even inside one DELETE". With the `UPDATE` made a no-op, the purge test still passes, because both rows go in one statement. The `UPDATE` is needed when a batch limit or a skipped lock separates the two rows. **Fix:** correct the comment and add a test with `limit=1`.
- [ ] **Two new behaviours have no test that fails without them** - removing `link.source = _inherited_source(...)` in the reactivation branch (`src/services/players.py:225`) and removing `skip_locked=True` from `refresh_tokens.py` both left the tests green. **Fix:** add a reactivation case to the link source test, and a purge test on two connections.
- [ ] **The ledger purge can delete a row whose objects were never purged** - `src/repositories/erasure.py` (`delete_past_retention`). It does not look at `objects_purged_at`, so after retention ends the only record of leftover files is gone. **Fix:** skip and log rows where `objects_purged_at IS NULL`, or have the DPO accept it.
- [ ] **A dead-lettered storage job does not say what failed** - `src/jobs/identity_jobs.py:373`. `_retry_or_give_up` now takes any exception but logs only the attempt count and id. **Fix:** log `error=type(exc).__name__` and the job name.
- [ ] **Two load scripts can pass below their target rate** - `tests/load/me.js:10`, `tests/load/admin_users.js:7`. Only `login.js` has a `dropped_iterations` threshold. Without it, k6 can drop iterations and still report success. **Fix:** add `dropped_iterations: ['count==0']` to both.
- [ ] **Documents disagree with the code** - `specs/MANIFEST.md:9` still says "designed" for the gap fixes, and its `api-designer-spec.md` row does not mention this change. `writing-plans-plan-gaps.md` still shows the replaced design (7-day window, one-off sweep, exemption for unconfirmed charges); only the architecture spec says that it wins. **Fix:** update the manifest and put a note at the top of the plan that points to G-1..G-5.

### Decisions still to confirm (not defects)
- Product / DPO: a child may edit only `school` and `timezone` (GAP-D2).
- Product: scope of the verification gate (GAP-D3).

### Positive Notes
- The purge job checks the erasure ledger before it deletes anything, and no transaction is open during storage I/O.
- The verification gate reads the locked parent row, not the 30 s principal cache, and covers retries of unconfirmed charges.
- Audit rows for expired impersonation tokens are limited in time, so an old token cannot grow the audit log forever.
- `COACH_ALREADY_ASSIGNED` names the trainer only to the coach, not to the inviting trainer.
- The tenant isolation test now fails when a new trainer route with an id is added without a case.

## Verification Evidence
- `uv run pytest --cov=src`: 1247 passed, 1 warning (JWT test key length), total coverage 99%.
- `ruff check .` passed; `ruff format --check .` 240 files formatted; `mypy .` no issues in 236 files; `git diff --check` clean before this section was added.
- Mutations in a scratch copy: removing the direct-charge gate and removing the expired-session check each failed a test; the three mutations named above survived.
- Not run: the k6 scripts, `EXPLAIN` for NFR-003, `pip-audit`.
- No source or test file is changed by this review. The sweep probe was a temporary test file in the worktree, since removed; the other probes ran in the scratch copy.
- DoD "no uncommitted changes" is not met: the change is uncommitted, including `src/core/object_keys.py`, migration 0007 and `tests/load/`.

---

# Second review of the Epic-01 gap fixes (uncommitted on `69c1fde`, worktree `epic-01-gaps`) — 2026-12-28

## Summary
Both Major and all seven Minor findings of the previous review are fixed. No Critical or Major issue remains in the code. Five new Minor findings. NFR-001 and NFR-004 are still missed; the product owner has to decide on them (see below).

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- None.

### Minor (Consider)
- [ ] **One locked predecessor ends the nightly token purge early** - `src/repositories/refresh_tokens.py:109`, `src/jobs/identity_jobs.py:315`. `purge_expired` leaves out successors whose predecessor is locked and returns the smaller count. The job reads a count below `_PURGE_BATCH` as "nothing left" and stops, also after a full batch. Confirmed with a probe: batch size 4, 22 expired rows, one predecessor locked, 19 rows left; without the lock, 0 left. The next night continues, so the effect is a delay, most visible on the first run with a backlog. **Fix:** return the number of rows selected separately from the number deleted, and stop on the first. Also stop when a batch deletes nothing, otherwise a blocked batch repeats forever.
- [ ] **NFR-002 and NFR-003 have no recorded figures** - `specs/architect-architecture.md:727`. The checklist says NFR-001..004 are measured, but "Load results" covers only NFR-001 and NFR-004. `tests/load/README.md` asks for p95 values for each run. **Fix:** add the p95 of `me.js` and `admin_users.js` and the `EXPLAIN` result, or limit the checklist line to what was measured.
- [ ] **The NFR-004 before/after rows use different worker counts** - `specs/architect-architecture.md`, "Load results". With the production hash, the early lock ran on 14 workers (13.68 s) and G-6 on 8 (5.99 s), so that pair does not show the gain of G-6 alone. The cheap-hash pair (5.74 s to 2.03 s, both on 8 workers) does. **Fix:** repeat the first row on 8 workers, or say in the text that only the second pair is comparable.
- [ ] **Longer ledger retention is not on the list for the DPO** - `specs/architect-architecture.md:751`, `README.md` (`purge_erasure_ledger` row). A ledger row now stays past `legal_retention_until` while its objects are not purged. Without a storage adapter that is every row, and each holds an email hash. G-1 records this as a change to D-06, but the CONFIRM item omits it and the README still says rows past retention are deleted. **Fix:** add it to CONFIRM and correct the README row.
- [ ] **The weaker link lock has no test** - `src/repositories/share_links.py:75`. Changing `FOR NO KEY UPDATE` back to `FOR UPDATE` leaves `test_registration_races.py` green. **Fix:** hold a `FOR KEY SHARE` lock on the link row in one connection and assert that a redeem does not wait.

### Decisions still open (not defects)
- Product owner: NFR-001 and NFR-004. Accept other targets, or name the production hardware and repeat the runs there. On this host the hash rate alone rules out both targets.
- Product / DPO: child-editable fields (GAP-D2), verification gate scope (GAP-D3).

### Previous findings
| Finding | Status |
|:---|:---|
| Sweep starvation | Fixed: ordered by `last_purge_attempt_at`, one attempt per row per run |
| NFR-001/004 without figures or cause | Fixed: figures, host and causes recorded; link row locked last |
| Token purge deadlock | Fixed: predecessors locked with `SKIP LOCKED` |
| `successor_id` comment and test | Fixed |
| Untested reactivation source and `skip_locked` | Fixed |
| Ledger purge of unpurged rows | Fixed: kept and logged |
| Dead-letter log | Fixed: job name and error type |
| `dropped_iterations` thresholds | Fixed in `me.js` and `admin_users.js` |
| Manifest and plan out of date | Fixed |

### Positive Notes
- `claim_use` re-checks the link in the same statement that counts the use, so reading the link unlocked cannot admit a signup on a deactivated link. The whole signup rolls back.
- The single-use coach invite keeps its early lock, and a test covers it.
- The sweep stamps each attempt in its own transaction before the storage call, so a hanging user also moves to the back.
- The lock test checks which statement waits in `pg_stat_activity`, not only that something waits.

## Verification Evidence
- `uv run pytest --cov=src`: 1254 passed, 1 warning, total coverage 99%.
- `ruff check .` passed; `ruff format --check .` 241 files formatted; `mypy .` no issues in 237 files; `git diff --check` clean before this section was added.
- Ten mutations in a scratch copy: nine failed a test (reactivation source, `successor_id` update, predecessor skip, `SKIP LOCKED` on the selection, sweep order, ledger filter, late lock for signups, ignored `claim_use` result, early lock for coach invites). The `FOR NO KEY UPDATE` one survived.
- Argon2 verify with the production parameters, measured again here: 23, 41, 45 and 43 per second at 1, 4, 8 and 14 threads. This matches the spec.
- Not run: the k6 scripts, so the latency tables are the implementer's figures; `EXPLAIN` for NFR-003; `pip-audit`; the migration downgrade.
- No source or test file in the worktree is changed by this review; the probe and mutations ran in the scratch copy.
- DoD "no uncommitted changes" is not met: the change is uncommitted, including `src/core/object_keys.py`, migration 0007, `tests/integration/test_token_purge_races.py` and `tests/load/`.

---

# Third review of the Epic-01 gap fixes (uncommitted on `69c1fde`, worktree `epic-01-gaps`) — 2026-12-28

## Summary
All five Minor findings of the second review are fixed, and the two code fixes have tests that fail without them. No Critical or Major issue. Three new Minor findings: one missing test and two documentation points. NFR-001 and NFR-004 are still missed on the development host and need a product owner decision.

Scope: the fixes for the second review, and the code and documents around them. The rest of the gap-fix change was covered by the two reviews above and was not reviewed again line by line.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- None.

### Minor (Consider)
- [ ] **No test covers more than one batch of one-time tokens** - `src/jobs/identity_jobs.py:318`. Replacing `if refresh_done and one_time < _PURGE_BATCH` with `if refresh_done` leaves the three related test files green (45 passed). The code is correct today, but a later change could leave most expired one-time tokens behind unnoticed. **Fix:** with `_PURGE_BATCH` patched to 2, add 5 expired one-time tokens and no expired refresh tokens, and assert that none is left.
- [ ] **D-06 still describes the old ledger purge** - `specs/architect-architecture.md:365` and `:448`. The text gives a `DELETE` on `legal_retention_until < :today` alone, and the checked GDPR item says the ledger is purged at that date. G-1 says it changes D-06, but D-06 does not point to G-1, and without a storage adapter no row is purged. **Fix:** add "changed by G-1" at both places.
- [ ] **The NFR-003 index check uses a narrower query than the endpoint** - `tests/load/README.md:30`, `specs/architect-architecture.md:698`. The `EXPLAIN` statement selects only `u.id`, so it reports an index-only scan. `AdminRepository.list_users` selects all user and profile columns. The requirement is still met: with all columns, on 10 000 rows, the plan here was a plain index scan on `ix_users_created_at_id` (0.06 ms execution). **Fix:** use `SELECT u.*, p.*` in the README and write "index scan" in the spec.

### Decisions still open (not defects)
- Product owner: NFR-001 and NFR-004 targets, or the production hardware on which to repeat the runs. NFR-005 belongs to the same decision: it wants one verification to take at least 100 ms, and the recorded 23 per second on one thread is about 43 ms.
- DPO: ledger rows kept past `legal_retention_until` (G-1).
- Product / DPO: child-editable fields (GAP-D2), verification gate scope (GAP-D3).

### Previous findings
| Finding | Status |
|:---|:---|
| Token purge stops early | Fixed: `PurgeBatch` separates selected from deleted rows; a batch that deletes nothing ends the refresh token part |
| NFR-002/003 without figures | Fixed: p95, load, worker count and index check recorded |
| NFR-004 rows with different worker counts | Fixed: all four rows on 8 workers, two runs each |
| Ledger retention missing for the DPO | Fixed in the CONFIRM list and the README; D-06 itself is still old (see above) |
| Weaker link lock without a test | Fixed: the new test times out with `FOR UPDATE` |

### Positive Notes
- The purge test covers both risks of the new stop condition: ending too early (batch size 2) and never ending (batch size 1).
- The link lock test uses a coach invite, the signup path that still takes the early lock, and says why.
- The load results state their limits: single host, noise level, which rows are diagnostic, and which cause was not measured.

## Verification Evidence
- `uv run pytest --cov=src`: 1257 passed, 1 warning, total coverage 99%.
- `ruff check .` passed; `ruff format --check .` 241 files formatted; `mypy .` no issues in 237 files; `git diff --check` clean before this section was added.
- Six mutations in a scratch copy, run against `test_token_purge_races.py`, `test_registration_races.py` and `test_identity_jobs.py`. Five failed a test: stop on the deleted count, no stop on an empty batch, refresh result ignored, selected count taken after filtering, `FOR UPDATE` on the link. The one-time token mutation survived.
- `EXPLAIN ANALYZE` on 10 000 users in a test container, with the README query and with all columns.
- Not run: the k6 scripts, so the latency tables are the implementer's figures; `pip-audit`; the migration downgrade.
- No source or test file in the worktree is changed by this review.
- DoD "no uncommitted changes" is not met: the change is uncommitted, including `src/core/object_keys.py`, migration 0007, `tests/integration/test_token_purge_races.py` and `tests/load/`.

---

# Fourth review of the Epic-01 gap fixes (uncommitted on `69c1fde`, worktree `epic-01-gaps`) — 2026-12-28

## Summary
All three Minor findings of the third review are fixed. No Critical or Major issue. One new Minor finding: a line in the manifest that still describes the old ledger purge. NFR-001 and NFR-004 are still missed on the development host and need a product owner decision.

Scope: the three fixes and the code and documents around them. The rest of the gap-fix change was covered by the three reviews above and was not reviewed again line by line.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- None.

### Minor (Consider)
- [ ] **The manifest still gives the old ledger rule** - `specs/MANIFEST.md:23`. It says `user_erasures` "is purged nightly at `legal_retention_until`". Since G-1, a row whose stored objects are not purged is kept, and without a storage adapter that is every row. Line 29 describes G-1 but does not mention this. **Fix:** add "except rows whose objects are not purged (G-1)" to line 23.

### Decisions still open (not defects)
- Product owner: NFR-001, NFR-004 and NFR-005 targets, or the production hardware on which to repeat the runs.
- DPO: ledger rows kept past `legal_retention_until` (G-1).
- Product / DPO: child-editable fields (GAP-D2), verification gate scope (GAP-D3).

### Previous findings
| Finding | Status |
|:---|:---|
| No test for more than one batch of one-time tokens | Fixed: 5 expired tokens with batch size 2; the mutation that survived before now fails this test |
| D-06 describes the old ledger purge | Fixed: D-06 and the GDPR checklist item both point to G-1 |
| NFR-003 index check narrower than the endpoint | Fixed: the README selects all columns and the spec says "index scan" |

### Positive Notes
- The new test adds no refresh tokens, so only the one-time token count can keep the loop running. It isolates the condition it covers.
- The D-06 note says what G-1 means today (no row is purged without an adapter), not only that the rule changed.

## Verification Evidence
- `uv run pytest --cov=src`: 1258 passed, 1 warning, total coverage 99%.
- `ruff check .` passed; `ruff format --check .` 241 files formatted; `mypy .` no issues in 237 files; `git diff --check` clean before this section was added.
- Three mutations of the stop condition in `purge_expired_tokens`, in a scratch copy, run against `test_identity_jobs.py` and `test_token_purge_races.py`: only `refresh_done`, only the one-time count, and `or` instead of `and`. Each failed a test.
- The README `EXPLAIN` statement on 10 000 users in a test container: index scan on `ix_users_created_at_id`, 0.09 to 0.14 ms execution, which matches the spec. The SQL that `AdminRepository.list_users` sends for an unfiltered first page has the same columns, join, order and limit.
- Not run: the k6 scripts, so the latency tables are the implementer's figures; `pip-audit`; the migration downgrade.
- No source or test file in the worktree is changed by this review.
- DoD "no uncommitted changes" is not met: the change is uncommitted, including `src/core/object_keys.py`, migration 0007, `tests/integration/test_token_purge_races.py` and `tests/load/`.

---

# Fifth review of the Epic-01 gap fixes (uncommitted on `69c1fde`, worktree `epic-01-gaps`) — 2026-12-28

## Summary
The Minor finding of the fourth review is fixed. No new findings. NFR-001 and NFR-004 are still missed on the development host and need a product owner decision.

Scope: the changed line in `specs/MANIFEST.md`, checked against the purge code, its test and the other documents that state the rule. By modification time, the manifest is the only file of the change edited after the fourth review. The rest of the gap-fix change was covered by the four reviews above and was not reviewed again.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- None.

### Minor (Consider)
- None.

### Decisions still open (not defects)
- Product owner: NFR-001, NFR-004 and NFR-005 targets, or the production hardware on which to repeat the runs.
- DPO: ledger rows kept past `legal_retention_until` (G-1).
- Product / DPO: child-editable fields (GAP-D2), verification gate scope (GAP-D3).

### Previous findings
| Finding | Status |
|:---|:---|
| The manifest still gives the old ledger rule | Fixed: `specs/MANIFEST.md:23` now says "except rows whose objects are not purged (G-1)" |

### Positive Notes
- The manifest, D-06, G-1, the GDPR checklist item, the README and `ErasureRepository.delete_past_retention` now state the same rule.
- The manifest names G-1 instead of repeating its reasoning, as `AGENTS.md` asks.

## Verification Evidence
- `uv run pytest`: 1258 passed, 1 warning. Coverage was not measured again.
- `ruff check .` passed; `ruff format --check .` 241 files formatted; `mypy .` no issues; `git diff --check` clean before this section was added.
- `test__purge_erasure_ledger__keeps_a_row_whose_objects_were_never_purged` covers the exception that the manifest describes.
- Not run: the k6 scripts, `pip-audit`, the migration downgrade.
- No source or test file in the worktree is changed by this review.
- DoD "no uncommitted changes" is not met: the change is uncommitted, including `src/core/object_keys.py`, migration 0007, `tests/integration/test_token_purge_races.py` and `tests/load/`.

---

# Review of the Epic-01 remaining gaps (`b34b3ad..e9dfa5b`, branch `feature/epic-01-remaining`) — 2026-12-28

## Summary
The four gaps are closed: trainer filter, admin coach availability, concurrency tests, OpenAPI errors and examples. No Critical or Major issue. Four Minor findings, all about the accuracy or test coverage of the generated error documentation. None changes runtime behaviour.

Scope: the six commits after `b34b3ad`. The local `main` is older than this base, so a diff against it shows the whole service.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- None.

### Minor (Consider)
- [ ] **`GET /me/availability` documents a 422 that it cannot return** - `src/api/v1/me/availability.py:23`. `_READ_CODES` contains `VALIDATION_ERROR`, but this route has no parameters and no body. It is the only one of the 61 operations with this mismatch. **Fix:** remove `VALIDATION_ERROR` from `_READ_CODES`. The generator already adds it to the three routes that have input.
- [ ] **No test protects the codes of `get_optional_principal`** - `src/api/openapi.py:41`, `tests/unit/test_openapi_schema.py:53`. With an empty tuple for this guard, `POST /auth/register` loses `IMPERSONATION_EXPIRED` and `AUDIT_UNAVAILABLE`, and the schema tests and the whole e2e suite still pass. The coverage test checks only that a guard is in the table, not its codes. **Fix:** add `("post", "/api/v1/auth/register", "401", "IMPERSONATION_EXPIRED")` and `("post", "/api/v1/auth/register", "503", "AUDIT_UNAVAILABLE")` to `test__openapi__guard_codes_are_listed`.
- [ ] **`GET /me` and `PATCH /me` can return an undocumented 404** - `src/api/v1/me/routes.py:54` and `:67`, raised in `src/services/profile.py:63`. It needs a user without a `profiles` row. The service creates both rows together, so this means damaged or manually inserted data. A temporary test that deleted the row got `404 NOT_FOUND` from `GET /me`, and the new e2e check reported it as undocumented. **Fix:** add `ErrorCode.NOT_FOUND` to both routes, or treat the case as an internal error.
- [ ] **The architecture spec uses an old name** - `specs/architect-architecture.md:799` says `_GUARD_CODES`; the code has `GUARD_CODES`. **Fix:** rename it in the spec.

### Decisions still open (not defects)
- Product: `403` instead of `404` for a wrong role on coach availability (FR-041 versus FR-013). Already recorded as CONFIRM in the architecture spec.
- The open items of the earlier reviews (NFR targets, DPO questions) are unchanged.

### Positive Notes
- The admin read has its own route behind `require_admin`. The trainer route gets no super_admin bypass, and the service docstring says that the method is cross-tenant.
- The trainer filter is in the one query behind every `links` array of `/me/players`, and the test also covers reactivation.
- The coach link test waits until all 20 requests are blocked on a database lock before it releases them, so the overlap is proven and does not depend on timing.
- The e2e client compares each error it receives with the schema. This check found the undocumented 404 above as soon as a test triggered it.

## Verification Evidence
- `uv run pytest`: 1347 passed, 1 warning. Coverage was not measured.
- `ruff check .` passed; `ruff format --check .` 245 files formatted; `mypy src tests` no issues in 241 files; `git diff --check` clean.
- Ten mutations in a scratch copy. Seven failed a test: trainer filter removed, active-coach check removed, `use_count` as read-modify-write, coach link lock removed (with and without the second guard), failed schema build cached, `require_parent` unmapped. Three survived: empty codes for `forbid_impersonation`, `register_rate_limit` and `get_optional_principal`. The first two do not change the current schema, because the routes also list those codes by hand; the third is the finding above.
- The coach availability of an erased coach is `404` (temporary test in the scratch copy).
- The concurrency module passed in three extra runs. In the static link test 200 requests are in flight, but the pool allows at most 20 open transactions. Both tests call the app in process (ASGI), not through a network server.
- Not run: the k6 scripts, `pip-audit`.
- No source or test file in the worktree is changed by this review. The change is committed; only this file is modified.

---

# Review of the fixes for the 4 minor findings (uncommitted, on top of `e9dfa5b`) — 2026-12-28

## Summary
All four findings of the previous review are fixed. No Critical or Major issue. One optional Minor finding about a test name. The generated schema changes in exactly three places, and runtime behaviour does not change.

## Status of the previous findings
- [x] `GET /me/availability` no longer documents a 422. The two PUT routes and the dependent GET keep it, because the generator adds it.
- [x] The `get_optional_principal` codes are tested: an empty tuple now fails two cases.
- [x] `GET /me` and `PATCH /me` document `404 NOT_FOUND`, which `ProfileService._load` can raise.
- [x] The architecture spec says `GUARD_CODES`. The old name remains only in `writing-plans-plan-epic01-remaining.md`, which is the historical plan.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- None.

### Minor (Consider)
- [ ] **The test name does not cover all of its cases** - `tests/unit/test_openapi_schema.py:73`. `test__openapi__guard_codes_are_listed` now also has two `/me` 404 cases. That code comes from the service and is listed by hand on the route, not derived from a guard. The admin availability 404 case already had the same mismatch. **Fix:** rename the test to `test__openapi__error_codes_are_listed`, or move the three 404 cases to their own test.

### Positive Notes
- `test__openapi__validation_error_needs_request_input` checks every operation, so it prevents the same false 422 on any route, not only on this one.

## Verification Evidence
- `uv run pytest`: 1352 passed, 1 warning (1347 before; the 5 new cases explain the difference). Coverage was not measured.
- `ruff check .` passed; `ruff format --check .` 245 files formatted; `mypy src tests` no issues in 241 files; `git diff --check` clean.
- Error responses in the schema, `e9dfa5b` against the working tree: added `GET /me` 404 and `PATCH /me` 404, removed `GET /me/availability` 422. No other difference in status codes or error codes.
- Mutations in a scratch copy, against the schema tests: each of the three code fixes reverted, and the `get_optional_principal` codes emptied. All four failed the expected test. Removing only `PASSWORD_CHANGE_REQUIRED` from that guard survives, but does not change the schema, because `/auth/register` also lists it by hand.
- Not run: the k6 scripts, `pip-audit`.
- This review changes only this file. DoD "no uncommitted changes" is not met until the fixes are committed.

---

# Review of the 14 Epic-01 partial-criteria tasks (`a3a2e0d..263f159`, branch `feature/epic-01-partials`) — 2026-12-30

## Summary
The change follows the plan and keeps the existing layering. All gates pass. No Critical issue, 3 Major, 7 Minor. The Major issues are a fail-open switch for free bookings, missing audit rows for the new state changes, and S3 signing errors that bypass the storage error contract.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- [ ] **Free bookings are enabled unless `ENVIRONMENT` is exactly `production`** - `src/api/lifespan.py` (`local_commerce`), `src/core/config.py:15`. `environment` is a free string with default `"local"`. If the variable is missing, or is `prod` or `Production`, `LocalPurchaseGateway` confirms priced bookings and no money moves. README and the architecture spec document this, but nothing enforces it. **Fix:** add an explicit opt-in such as `local_commerce_enabled: bool = False`, and refuse to start when it is true in production. Restricting `environment` to a `Literal` catches typos, but not a missing variable.
- [ ] **New state changes write no domain audit row** - `src/services/rsvps.py` (`_book`), `src/services/payment_methods.py` (`add`, `remove`), `src/services/events.py` (`create`). `specs/architect-architecture.md` section 3 requires an audit row in the same transaction for state-changing actions. Parent approvals comply; a direct booking does not. Under impersonation the middleware still records the request, but the services never receive `principal.act`. **Fix:** record `payment_method.added`, `payment_method.removed` and `event.created` in the existing transactions, with ids only and `act_user_id`. The adapter commits a direct booking in its own transaction, so choose where that row is written. Also decide whether `POST /me/payment-methods` needs `forbid_impersonation`: its effect outlives the session, which is the documented reason for that guard.
- [ ] **S3 signing errors become 500 instead of 502** - `src/integrations/s3_storage.py` (`presign_upload`, `url_for`). Both call `generate_presigned_url` outside `_call`, so `BotoCoreError` is not translated to `ObjectStorageError`. Reproduced with a bucket and no credentials: both raise `NoCredentialsError`. `Settings` accepts that configuration. `GET /me` would then fail for every user with an avatar. With role credentials, a refresh during signing also blocks the event loop. **Fix:** translate the error in both methods, let `url_for` log and return `None`, and run `presign_upload` through `_call`. `url_for` is synchronous, so resolve credentials at startup. Add a test without credentials.

### Minor (Consider)
- [ ] **Upcoming events are sorted by creation time** - `src/repositories/events.py` (`list_upcoming`). An event tomorrow that was created last is on the last page. **Fix:** use a keyset on `(starts_at, id)` with an index on `(trainer_id, starts_at, id)`.
- [ ] **A trainer can create an event in the past** - `src/services/events.py` (`create`). It returns 201, but nobody can book the event, and once ended it is not listed. **Fix:** reject `starts_at <= clock.now()`.
- [ ] **`check_conflict` reports a conflict for every slot that reaches or crosses midnight** - `src/services/availability.py` (`check_conflict`, `_spans`). Reproduced with all seven days available from 00:00 to 23:59, and to `time.max`: 22:00-24:00 and 23:00-01:00 both conflict. The limit was reported before, but event zones make such slots more common. **Fix:** agree an end-of-day value, for example treat `time.max` as the next midnight.
- [ ] **A direct booking can be created after the link ends** - `src/services/rsvps.py` (`request`, `_book`). The adult path relies on the token scope, and no path holds a link lock during the gateway call. A link removal that commits between the check and `complete` leaves a confirmed RSVP without a link. `ApprovalService` rechecks the link under a lock. **Fix:** recheck the link under a lock on the adult path, and record the remaining window as a rule for the Epic-02 adapter.
- [ ] **A retry after a direct-booking timeout returns 409** - `src/services/rsvps.py` (`request`). If the booking committed but the client got 502, `is_booked` answers "Already booked" before the idempotent gateway call. **Fix:** return the confirmed result when the existing row has the derived direct-booking key.
- [ ] **Removed payment methods keep the provider token** - `src/services/payment_methods.py` (`remove`). The token stays until account erasure, with no stated reason. **Fix:** delete the row, or clear the token and document the retention.
- [ ] **`scan` reports every file as clean** - `src/integrations/s3_storage.py` (`scan`). README says that no scanner exists, but `specs/api-designer-spec.md` still lists a virus scan as an upload check. Setting `S3_BUCKET` therefore enables unscanned uploads. **Fix:** correct the API spec and log a startup warning until a scanner is chosen.

### Decisions to confirm (not defects)
- A3: windows are read in the profile zone and compared with the event as instants.
- A4: an admin with an expired token gets 404 on coach availability, so the client gets no refresh signal.
- A8: a child spends tokens directly when the parent turned approval off. US-01.05 allows this, but US-01.06 says a child may not complete a purchase.

### Positive Notes
- The `approval_id` key, the cancellation tombstone and the partial unique index prevent double booking. A test with ten parallel approvals proves one booking.
- `rsvps` has no foreign keys, and the model explains the lock wait that this avoids.
- Presigned uploads sign the size and `If-None-Match`; tests against an S3-compatible server prove both limits.
- `delete_prefix` removes object versions and treats per-key failures as errors, which erasure needs.
- Event and payment-method reads always filter by tenant or owner, and the permission matrix covers all new routes.

## Verification Evidence
- `uv run pytest -q`: 1445 passed, 1 warning (209 s). Coverage was not measured.
- `ruff check .` passed; `ruff format --check .` 267 files formatted; `mypy .` no issues in 263 files; `git diff --check` clean.
- Two scratch scripts reproduced the missing-credentials error and the midnight conflicts. The other findings come from reading the code.
- Not run: the coverage gate of plan Task 14 (at least 85 % on `src/services` and `src/api`), k6, `pip-audit`, a real AWS bucket.
- DoD: `writing-plans-plan-epic01-partials.md` is untracked in the worktree, and this file is modified. Commit both before merge.

## Resolution (2026-12-30)

**Major, all fixed**
- Free bookings: new `LOCAL_COMMERCE_ENABLED` flag, off by default, refused when `ENVIRONMENT` is `production` or `prod`.
- Audit rows: `event.created`, `payment_method.added`, `payment_method.removed`, `rsvp.booked`. `POST /me/payment-methods` now has `forbid_impersonation`.
- S3 signing: `presign_upload` runs through `_call` (502); `url_for` logs and returns `None`. A role credential refresh inside `url_for` can still block the event loop.

**Minor**
| Finding | Result |
|:---|:---|
| Events sorted by creation time | Fixed: keyset and index on `starts_at` (migration 0009 edited, not yet released) |
| Event in the past | Fixed: 422 |
| Midnight conflicts | Deferred: the end-of-day value needs a decision |
| Booking after the link ends | Fixed: owner and link rows locked across the gateway call |
| Retry returns 409 | Fixed: a repeated direct booking returns 201 |
| Removed methods keep the token | Deferred: the plan requires deactivation; retention needs a DPO decision |
| `scan` reports clean | Fixed: API spec corrected, startup warning added. No scanner yet |

---

# Review of the fixes for the partial-criteria findings (uncommitted, on top of `263f159`) — 2026-12-30

## Summary
All three Major findings are fixed, and the five Minor fixes work. No Critical or Major issue remains. 5 new Minor issues: one in the new audit code, two at the edges of the direct-booking path, and two test gaps.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- None.

### Minor (Consider)
- [ ] **The link recheck has no effective test** - `tests/e2e/test_events_routes.py` (`test__rsvp__link_ended_before_the_charge_books_nothing`). The test ends the link before the request, and an earlier check refuses it. It still passes when the recheck in `RsvpService._book` is removed, and also when only its row lock is removed. The code itself is correct: a probe that ended the link between the approval check and the booking got 404 with no booking, and an unlink during the gateway call waited. **Fix:** end the link after `ApprovalService.request` returns, and add a test with an unlink during a slow `complete`.
- [ ] **Parallel removals of one payment method** - `src/services/payment_methods.py` (`remove`), `src/repositories/payment_methods.py` (`get_active`). The row is read without a lock. Reproduced: two overlapping deletes both return and write two `payment_method.removed` rows. If the row is deleted in between, as erasure does, `remove` raises `StaleDataError`, which is not a domain error. **Fix:** lock the user with `get_for_update`, as `add` does, before reading the method.
- [ ] **A gateway failure other than a timeout is not mapped to 502** - `src/services/rsvps.py` (`_complete`). Only `TimeoutError` is translated. Reproduced: a `ConnectionError` from `complete` leaves the service unchanged, so the client gets a 500. The API spec promises `502 NOT_AVAILABLE`, and `ApprovalService` handles every other exception as an unknown outcome. This predates the fixes. **Fix:** let `DomainError` pass, log any other exception and raise `NOT_AVAILABLE`.
- [ ] **A child's token setting is not rechecked before the booking** - `src/services/rsvps.py` (`_book`). If the parent turns approval on after `ApprovalService.request` returns `None`, the booking still goes through. Reproduced. The window is short. **Fix:** lock the profile between the owner and trainer rows (the order `ApprovalService` uses) and recheck `token_spend_requires_approval`, or document the window.
- [ ] **No test covers the opt-in wiring** - `src/api/lifespan.py`. With `local_commerce = True` hard-coded, the config, S3 signing, event, payment-method, RSVP and local-commerce tests all pass. The `Settings` guard is tested; the choice of adapter is not. **Fix:** move the choice into a small function, like `build_object_storage`, and test both values.

### Status of the previous findings
| Finding | Status |
|:---|:---|
| Major: free bookings by default | Fixed. Off by default; refused for `production` and `prod` in any case. Other names, such as `live`, are not recognised, but the flag must still be set on purpose |
| Major: missing audit rows | Fixed. Rows are written in the service transaction with `act_user_id`; adding a method is refused under impersonation |
| Major: S3 signing errors | Fixed. `presign_upload` raises `ObjectStorageError`; `url_for` returns `None` |
| Minor: event order, past events, booking after the link ends, retry 409, `scan` documentation | Fixed |
| Minor: midnight conflicts, token retention | Deferred; both reasons are recorded and need a product or DPO decision |

### Notes
- Migration 0009 was edited in place. A database that already ran it keeps the old index and must be recreated or downgraded first.
- `url_for` can still block the event loop while role credentials refresh. The Resolution section records this.

### Positive Notes
- The direct booking now takes the owner, trainer and link locks in the same relative order as approvals.
- A retry writes a missing `rsvp.booked` row, so a failed commit after the adapter's commit repairs itself.
- The signing tests disable every credential source, so they do not depend on the developer's machine.
- README and both specs match the new flag, audit and retry behaviour.

## Verification Evidence
- `uv run pytest -q`: 1458 passed, 1 warning (289 s). Coverage was not measured.
- `ruff check .` passed; `ruff format --check .` 268 files formatted; `mypy .` no issues in 264 files; `git diff --check` clean.
- Ten mutations in a scratch copy, run against the six related test files: seven were caught. The survivors are the link recheck, its lock and the adapter choice.
- Six scratch probes against the test database gave the reproduced results above.
- Not run: the coverage gate of plan Task 14, k6, `pip-audit`, a real AWS bucket.
- DoD: the fixes, `tests/unit/test_s3_signing.py`, the plan file and this file are uncommitted. Commit them before merge.

## Resolution of the 5 Minor findings (2026-12-30)

| Finding | Result |
|:---|:---|
| Link recheck untested | Fixed: `tests/integration/test_rsvp_races.py` ends the link after the approval check, and tries to end it during `complete`. Both fail when the recheck or its lock is removed |
| Parallel removals | Fixed: `remove` locks the user row first |
| Gateway failure other than a timeout | Fixed: any non-domain error is logged by type and returned as `502 NOT_AVAILABLE` |
| Token setting not rechecked | Fixed: the child profile is locked and rechecked; `409`, and a repeat returns `202` |
| Opt-in wiring untested | Fixed: `build_commerce_gateways` with a test for both values |

Verification: `pytest` 1467 passed; `ruff check`, `ruff format --check`, `mypy .`, `git diff --check` clean. Coverage not measured. Not committed.

---

# Review of the 5 Minor fixes (uncommitted, on top of `263f159`) — 2026-12-30

## Summary
All five Minor findings are fixed, and each fix has a test that fails when the fix is reverted. No Critical or Major issue. 2 new Minor issues, both missing tests for behaviour that works today.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- None.

### Minor (Consider)
- [ ] **No test covers a refusal from the gateway on a direct booking** - `src/services/rsvps.py` (`_complete`, `except DomainError: raise`). With that clause removed, all 53 related tests pass, although every refusal (`404` event gone, `409` already booked) would become `502 NOT_AVAILABLE`. A probe confirmed that the current code passes the refusal through. **Fix:** add a case with `PurchaseNotChargedError(ErrorCode.NOT_FOUND, ...)` next to `test__rsvp__gateway_failure_is_not_available`.
- [ ] **No test covers a repeated child booking after the parent turns approval on** - `src/services/rsvps.py` (`request`, `unapproved_child=child is not None and not is_retry`). With `not is_retry` removed there, all 53 related tests pass, although a repeat of a confirmed booking would return `409` instead of the documented `201`. A probe confirmed that the current code confirms the booking. **Fix:** extend `test__rsvp_flow__repeating_a_direct_booking_confirms_it_and_audits_once`, setting `token_spend_requires_approval` to true between the two requests.

### Status of the previous findings
| Finding | Status |
|:---|:---|
| Link recheck untested | Fixed. Removing the recheck fails one test, removing its lock fails another |
| Parallel removals of a payment method | Fixed. The user row is locked first, the same lock as `add` |
| Gateway failure other than a timeout | Fixed. Logged by type only and returned as `502` |
| Token setting not rechecked | Fixed. The profile is locked in the same order as in `ApprovalService`. A probe confirmed `409`, then a pending approval on the repeat |
| Opt-in wiring untested | Fixed. `build_commerce_gateways` is tested for both values. The one-line call in `lifespan.py` is still not exercised by the related tests; this is acceptable |

### Still open from earlier reviews
- Midnight availability conflicts need a product decision. Provider-token retention needs a DPO decision.
- `url_for` can block the event loop while role credentials refresh.
- A database that already ran the earlier version of migration 0009 must be recreated or downgraded first.

### Positive Notes
- The race tests use committed transactions and separate connections, so they test the real row locks.
- The locked reads refresh rows already loaded in the session, so the rechecks do not use stale values.
- Both specs describe the new `409` and the locks held during the gateway call.

## Verification Evidence
- `uv run pytest -q`: 1467 passed, 1 warning (266 s).
- Coverage of `src/services` and `src/api`: 99 % together (`rsvps.py` 93 %, `payment_methods.py` 96 %). This meets the 85 % gate of plan Task 14.
- `ruff check .` passed; `ruff format --check .` 269 files formatted; `mypy .` no issues in 265 files; `git diff --check` clean.
- Ten mutations in a scratch copy, run against the five related test files: seven were caught. The survivors are the two Minor issues above and the call in `lifespan.py`.
- Three scratch probes against the test database gave the confirmed results above.
- Not run: k6, `pip-audit`, a real AWS bucket.
- DoD: all fixes, the two new test files, the plan file and this file are uncommitted. Commit them before merge.

---

# Review of the tests for the 2 Minor findings (uncommitted, on top of `263f159`) — 2026-12-30

## Summary
Both Minor findings are fixed, and each new test fails when the behaviour it covers is broken. No Critical or Major issue. 2 new Minor issues, both in tests; the production code is correct.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- None.

### Minor (Consider)
- [ ] **No test covers a request for an event already booked through an approval** - `src/services/rsvps.py:78-79` (`request`, "Already booked."). The full suite never reaches line 79, and with the check disabled the 30 related tests pass. The API spec documents this `409`. A probe confirmed that the current code returns it; with the check disabled, the parent gets a second pending approval for a seat that is already booked. This predates the new tests. **Fix:** in `tests/integration/test_rsvp_approval_flow.py`, approve a request, repeat the RSVP, and assert `INVALID_STATE_TRANSITION` and one `PurchaseApproval` row.
- [ ] **Repeated setup** - `tests/integration/test_rsvp_approval_flow.py:119-123` and `:143-147`. The same block turns approval off and makes the event token-priced. **Fix:** move it into a helper at the bottom of the module, such as `_allow_token_spend(engine, family)`.

### Status of the previous findings
| Finding | Status |
|:---|:---|
| Gateway refusal on a direct booking untested | Fixed. Covers `PurchaseNotChargedError` and a plain `DomainError`, and asserts that no audit row is written |
| Repeated child booking after approval is turned on untested | Fixed. Asserts no approval, one booking and one audit row |

### Still open from earlier reviews
- Midnight availability conflicts need a product decision. Provider-token retention needs a DPO decision.
- `url_for` can block the event loop while role credentials refresh.
- A database that already ran the earlier version of migration 0009 must be recreated or downgraded first.

### Positive Notes
- The refusal test asserts that the caller gets the same exception object, so a changed code or message would also fail.
- The repeat test uses the real local adapter and committed transactions.

## Verification Evidence
- `uv run pytest -q --cov=src`: 1470 passed, 1 warning (297 s). Coverage 99 % in total, `rsvps.py` 95 % (not covered: lines 74, 79, 130, 134, 158).
- `ruff check .` passed; `ruff format --check .` 269 files formatted; `mypy .` no issues in 265 files; `git diff --check` clean.
- Six mutations of `rsvps.py` in a scratch copy, run against three related test files (30 tests): five were caught. The survivor is the first Minor issue.
- Not run: k6, `pip-audit`, a real AWS bucket.
- DoD: all fixes, the new test files, the plan file and this file are uncommitted. Commit them before merge.

---

# Review of the "Already booked" test and the setup helper (uncommitted, on top of `263f159`) — 2026-12-30

## Summary
Both Minor findings are fixed. The new test fails when the check it covers is disabled or returns a different error code. No new issues.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- None.

### Minor (Consider)
- None.

### Status of the previous findings
| Finding | Status |
|:---|:---|
| Request for an event already booked through an approval untested | Fixed by `test__rsvp_flow__repeat_of_an_approved_booking_is_refused`. Asserts the code, the message, one approval and one booking |
| Repeated setup | Fixed. `_allow_token_spend` replaces both copies |

### Still open from earlier reviews
- Midnight availability conflicts need a product decision. Provider-token retention needs a DPO decision.
- `url_for` can block the event loop while role credentials refresh.
- A database that already ran the earlier version of migration 0009 must be recreated or downgraded first.

### Positive Notes
- The test compares the full list of approval ids, so a second pending approval would fail it.
- The test uses the real local adapter and committed transactions.

## Verification Evidence
- `uv run pytest -q`: 1471 passed, 1 warning (288 s). Coverage was not measured again.
- `ruff check .` passed; `ruff format --check .` 269 files formatted; `mypy src tests` no issues in 265 files; `git diff --check` clean.
- Four mutations of `rsvps.py` in a scratch copy, run against `test_rsvp_approval_flow.py` and `test_rsvp_races.py` (14 tests): three were caught. The survivor treats every booking as a retry; the local adapter then refuses with the same code and message, so the caller sees no difference.
- Not run: k6, `pip-audit`, a real AWS bucket.
- DoD: 28 changed or new files are uncommitted, including this file. Commit them before merge.

---

# Review of the final 8 Epic-01 criteria (`943e84e..8abd952`, branch `feature/epic-01-final`) — 2026-12-30

## Summary
All eight criteria are implemented, and every gate passes. One Major issue: erasing a child login can deadlock with the parent deleting the same dependent. This was reproduced against Postgres. No critical issues; 1 Major, 6 Minor, and 2 decisions to confirm before merge.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- [ ] **Deadlock between child erasure and dependent delete** - `src/services/erasure.py` (`erase`), `src/services/players.py` (`PlayerService.delete`, phase 3). Erasure locks parent, child user, then profile. `delete` locks profile, links, then child user, and never locks the parent, so the comment "Parent row first, the order of profile delete and approvals: no deadlock" is wrong for delete. Postgres aborts one side with `deadlock detected`, which the API reports as `500 INTERNAL_ERROR`; that side rolls back.
  **Fix:** call `await self._lock_active_owner(owner_id)` first in phase 3 of `delete`, and add a race test.

### Minor (Consider)
- [ ] **New scrub clauses are untested** - `src/repositories/erasure.py` (`scrub_approvals`). With both the `player_profile_id` clause and the `response_body` clause removed, the 20 erasure tests still pass. **Fix:** erase a child login that has a pending approval, a denied one with a note, and a parent idempotency row holding that note.
- [ ] **Stale and contradictory architecture text** - `specs/architect-architecture.md`. The "Open" paragraph still says the child's profile data is kept and repeats the NFR-003 sentence. "The adapter commits separately" contradicts the joined transaction. The pool bullet mixes unlinks with "7 concurrent approves", which now use one connection.
- [ ] **Unclear exception in the API spec** - `specs/api-designer-spec.md`, trainer coach availability: "The exception is an expired or closed impersonation, which is also `404`" is not an exception. **Fix:** list it with the other refused callers.
- [ ] **`PrincipalState.status` is no longer read** - `src/services/principal_cache.py`, `src/api/deps.py`. It is still cached and parsed. **Fix:** remove it, or comment why it stays.
- [ ] **Duplicate guard body** - `src/api/deps.py`: `forbid_impersonation` and `forbid_impersonated_admin` differ only in the principal dependency. **Fix:** share one private check.
- [ ] **Content gaps** - trainer erasure leaves `content_items.title` and `body` unchanged, and `GET /content` has no pagination test. There is no write API yet, so record the erasure rule for Epic-04.

### Decisions to confirm before merge
- **DPO:** erasing a child login irreversibly anonymises the dependent profile the parent manages (plan D6). The specs say confirmation is pending.
- **Security owner:** `src/api/impersonation.py` now audits expired impersonation tokens of any age, before any rate limit (plan D2). A leaked old token can grow the append-only `audit_log` without bound. The criterion asks for it; an IP limit ahead of the audit write would cap it by refusing the excess requests.

### Positive Notes
- The unlink re-check works because bookings lock the same link row; the test covers all three unlink paths.
- The savepoint keeps the approval transaction usable after a refused booking, and both failure tests check that no booking survives.
- The admin 403 test enumerates routes from the app, so new admin routes are covered automatically.
- The content table is granted `SELECT` only, and each query takes the tenant id from the token scope.

## Verification Evidence
- `uv run pytest -q`: 1494 passed, 1 warning (306 s).
- `ruff check .` passed; `ruff format --check .` 278 files formatted; `mypy src tests` no issues in 274 files; `git diff --check` clean.
- Deadlock: throwaway test outside the repository, real Postgres 16, with the interleaving forced by patched pauses. Delete succeeded; erasure failed with `deadlock detected`.
- Mutation: scratch copy with both new scrub clauses removed, four erasure test files, 20 passed.
- Not run: coverage, k6 (the load results predate the extra status query on each authenticated request), `pip-audit`.
- DoD: this file is uncommitted.

---

# Review of the deadlock fix and the 6 Minor fixes (uncommitted, on top of `8abd952`) — 2026-12-30

## Summary
The Major finding and all six Minor findings are fixed, and every gate passes. The three behaviours covered by the race and erasure tests each fail a test when their code is removed. No new issues found.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- None.

### Minor (Consider)
- None.

### Status of the previous findings
- [x] **Major, deadlock** - `src/services/players.py:185`. Phase 3 of `delete` now locks the owner row before the profile, links and child user. Erasure of a child login also locks that row first, so the two serialise.
- [x] **Untested scrub clauses** - `tests/e2e/test_admin_erasure.py`. The new test covers pending and denied approvals and the parent's stored response, and checks that a sibling's stored response survives.
- [x] **Stale architecture text** - `specs/architect-architecture.md`. The contradictions are gone and the lock order is recorded.
- [x] **API spec exception** - `specs/api-designer-spec.md`. Expired or closed impersonation is listed with the other refused callers.
- [x] **`PrincipalState.status`** - kept, with a comment. The reason holds: the cache reader at `943e84e`, before this branch, requires the key.
- [x] **Duplicate guard body** - `src/api/deps.py`. Both dependencies call `_check_if_not_impersonating`.
- [x] **Content gaps** - pagination test added; the erasure rule for authored content is recorded as open for Epic-04.

### Accepted trade-off
- `delete` now holds the parent's `users` row during the second commitment check, which is limited to 3 s. Other requests that lock that row, such as a purchase by the child, wait for it. Direct bookings already do the same.

### Decisions still to confirm before merge
- **DPO:** erasing a child login irreversibly anonymises the dependent profile the parent manages.
- **Security owner:** expired impersonation tokens of any age are audited before any rate limit, so a leaked token can grow `audit_log` without bound.

### Positive Notes
- The race test recreates the interleaving that deadlocked, against real Postgres. It waits 0.3 s for the erasure to reach its locks, which was enough here to catch the regression.
- Other paths that lock the same rows (approvals, bookings, child login creation, trainer link and unlink, availability) were read; no other lock cycle with `delete` or erasure was found.

## Verification Evidence
- `uv run pytest -q`: 1497 passed, 1 warning (227 s).
- `ruff check .` passed; `ruff format --check .` 278 files formatted; `mypy .` no issues in 274 files; `git diff --check` clean.
- Mutations in a scratch copy, each caught: owner lock removed from `delete` (race test fails with a Postgres error on the profile lock); `player_profile_id` clause removed from `scrub_approvals`; `response_body` clause removed.
- Not run: coverage, k6, `pip-audit`.
- DoD: 9 changed files are uncommitted, including this file. Commit them before merge.

---

# Review of the committed fixes (`8abd952..c9e616a`: `3f3a625`, `020b4f2`, `c9e616a`) — 2026-12-30

## Summary
The deadlock fix and the six Minor fixes are committed, the working tree was clean before this review, and every gate passes on the committed state. No new code issues found.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- None.

### Minor (Consider)
- None.

### Notes (no action needed)
- `c9e616a` is titled as a review and verify record, but it also holds the spec corrections (`specs/api-designer-spec.md`, `specs/architect-architecture.md`).
- `verify-report.md` still shows "Uncommitted changes: WARN" because it was written before the commits. These commits resolve that item.

### Decisions still to confirm before merge
- **DPO:** erasing a child login irreversibly anonymises the dependent profile the parent manages.
- **Security owner:** expired impersonation tokens of any age are audited before any rate limit, so a leaked token can grow `audit_log` without bound.

### Positive Notes
- `PlayerService.delete` and child erasure both lock the parent's `users` row first, so the lock-order comment in `src/services/erasure.py` is now correct for delete.
- The behaviour fix and its race test are in one commit, separate from the refactor and the documents.

## Verification Evidence
- `uv run pytest -q`: 1497 passed, 1 warning (243 s).
- `ruff check .` passed; `ruff format --check .` 278 files formatted; `mypy .` no issues in 274 files; `git diff --check 943e84e HEAD` clean.
- Not run: coverage, k6, `pip-audit`. The mutation checks from the previous review were not repeated.
- DoD: this section is the only uncommitted change.

---

# Review of the last three Epic-01 criteria: 01.04#1, 01.06#4, 01.07#6 (uncommitted on `62f343e`, worktree `epic-01-last3`) — 2026-12-30

## Summary
All three criteria are met and the code follows L-1..L-3 in `architect-architecture.md`. No Critical or Major issues, 2 Minor. Every gate passes.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- None.

### Minor (Consider)
- [x] **Inactive-profile check has no test** - `src/jobs/identity_jobs.py:158`. The job now loads the profile by id, so it checks `profile.is_active` itself. With that check removed, all 34 tests in `tests/integration/test_identity_jobs.py` still pass. Fix: add a case where the child's profile is deactivated between enqueue and run, and expect no mail.
- [x] **A failed notice can keep more than "an empty result"** - `src/jobs/worker.py:66`, `specs/architect-architecture.md` L-2. ARQ also keeps the result when the job raises, and that result is the serialized exception. In a probe, an address in the exception message was readable in Redis for the full hour. `EmailDeliveryError` is safe (it is retried, then swallowed), and database errors hide their parameters, but any other exception from an `EmailSender` is stored as is. There is no exposure today: the only sender is the console one. Fix: before a real provider is added, require senders to raise only `EmailDeliveryError` without the address, and correct the L-2 sentence and its checklist line.

### Decision still to confirm
- **Product owner:** one hour as the merge window (open item in L-2). An unexpected exception in the job, such as a short database outage, is not retried and also silences that child and link for the hour. L-2 accepts this loss.

### Positive Notes
- `add_trainer` keeps its lock order and still returns the same `404` for an unknown, inactive or unlinked trainer when no active link exists.
- The header is rendered in one place, so it also reaches the `500` built outside the user middleware. Its value comes only from a verified token.
- The limiter was removed completely: constant, constructor argument, factory wiring and tests.
- Job payload and job id match the job table in section 12 of the epic.

## Verification Evidence
- `uv run pytest -q`: 1504 passed, 1 warning (227 s).
- `ruff check .` passed; `ruff format --check .` 278 files formatted; `mypy .` no issues in 274 files; `git diff --check` clean.
- ARQ probe (installed version, fakeredis, worker default `keep_result=0`): a repeated job id was refused while queued and after the job ended, with a result TTL of 3600 s; another id was accepted. The repository's own tests check only the setting, not this behaviour.
- Mutations in a scratch copy: parent-link check removed (caught), header rendering removed (caught by 2 tests), `is_active` check removed (not caught, see Minor 1).
- Not run: coverage, k6, `pip-audit`.
- DoD: 20 modified files, the new plan file and this file are uncommitted. Commit them before merge.

---

# Re-review: inactive-profile test and L-2 sender contract (uncommitted on `62f343e`, worktree `epic-01-last3`) — 2026-12-30

## Summary
Both Minor findings of the previous review are fixed, and the fixes add no new issues. No Critical, Major or Minor findings. Every gate passes.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- None.

### Minor (Consider)
- None.

### Decision still to confirm
- **Product owner:** one hour as the merge window (open item in L-2), unchanged.

### Positive Notes
- The new test deactivates the profile while the owner stays active, so only the job's own `is_active` check can stop the mail.
- L-2 now says that a raised exception is kept for the hour with its message. This matches the installed ARQ code (`run_job` stores the result of a failed job under the function's own `keep_result`).
- The sender contract is stated on the port (`src/core/ports.py`), where the author of a real provider will see it. `ConsoleEmailSender`, the only production sender, meets it: it never logs or raises with the address. The contract is documentation only; nothing enforces it.

## Verification Evidence
- `uv run pytest -q`: 1505 passed, 1 warning (228 s).
- `ruff check .` passed; `ruff format --check .` 278 files formatted; `mypy .` no issues in 274 files; `git diff --check` clean.
- Mutation in a scratch copy: with the `is_active` check removed, only `test__notify_parent_share_link_blocked__inactive_profile_sends_nothing` fails (34 others pass). Unmodified copy: 35 passed.
- Not run: coverage, k6, `pip-audit`. The ARQ probe and the other mutations of the previous review were not repeated.
- DoD: 22 modified files (this one included) and the new plan file are uncommitted. Commit them before merge.

---

# Review of the deactivated trainer fixes: 01.12#3 (uncommitted on `61379ae`, worktree `epic-01-012-3`) — 2026-12-31

## Summary
The change meets the criterion and matches H-1 and H-2. No Critical or Major findings, 2 Minor. Every gate passes.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- None.

### Minor (Consider)
- [x] **The approval notice ignores the trainer status** - `src/jobs/identity_jobs.py:120`. A `notify_parent_approval_request`
  job that runs or retries after the deactivation still mails the parent, whose list is now empty. The architecture section
  records it as a known gap. The window is short, because `request` needs an active trainer.
  **Fix:** also require an active trainer before choosing the recipient, with a job test; or keep the gap as accepted.
- [x] **The best-effort promise of H-2 has no test on this path** - `src/services/admin.py:289-290`. The existing
  Redis-failure test for `_set_active` uses a player and patches only `PrincipalCache`, so it never reaches the branding
  delete. If `forget_public` stopped catching `RedisError`, a committed deactivation would answer 500 unnoticed.
  **Fix:** deactivate a trainer with the Redis `delete` call raising `RedisError`; assert the view and the committed status.

### Decision still to confirm
- **Product owner:** a request with an unconfirmed charge stays visible for a deactivated trainer (open item in H-1).

### Positive Notes
- The filter is in the query, so pages stay full and reactivation needs no data repair.
- Unconfirmed charges stay visible and can be settled without a new charge. Approve still checks the trainer under lock, so
  hiding a row is not used as authorization.
- The cache delete runs after the commit and reuses the callable pattern of `ErasureService`.
- The other player and public reads checked (links, contexts, public coach, share link preview, branding query) already
  require an active trainer. Events and content are read by the tenant in the caller's context.

## Verification Evidence
- `uv run --no-sync pytest -q`: 1515 passed, 1 warning (236 s).
- `ruff check .` passed; `ruff format --check .` 278 files formatted; `mypy src tests` no issues in 274 files; `git diff --check` clean.
- Mutations in a scratch copy, on the 3 changed test files (66 passed unmodified): cache delete removed (2 tests fail), delete
  only on deactivate (1 fails), trainer filter removed (2 fail), unconfirmed rows hidden too (1 fails).
- Not run: coverage, k6, `pip-audit`.
- DoD: 10 modified files (this one included) and the new plan file are uncommitted. Commit them before merge.

---

# Re-review: approval notice and Redis failure test (uncommitted on `61379ae`, worktree `epic-01-012-3`) — 2026-12-31

## Summary
Both Minor findings of the previous review are fixed, with no code defects found in the fixes. No Critical or Major findings,
2 Minor, both in documents. Every gate passes.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- None.

### Minor (Consider)
- [x] **The commit steps leave a file behind** - `tasks/TASK-001/writing-plans-plan-epic01-012-3.md`, Task 3, step 3. `git add` does
  not name `tasks/TASK-001/code-reviewer-findings.md`, which is modified, so the expected empty `git status --short` cannot occur.
  The recorded gate count (1515) is also out of date: the tree now has 1518 tests.
  **Fix:** add the findings file to step 3 and update the count.
- [x] **H-1 still says that only the list changes** - `specs/architect-architecture.md`, H-1, first bullet: "Only the `pending` list
  changes". The notice job now follows the same rule, and only the "Open items" section says so.
  **Fix:** name the notice job in that bullet.

### Decision still to confirm
- **Product owner:** a request with an unconfirmed charge stays visible for a deactivated trainer (H-1). The notice job now
  depends on the same decision.

### Positive Notes
- The job reads the status at send time, so a retry after the deactivation is covered too.
- The job and the list apply the same rule, including the exception for an unconfirmed charge. The rule exists once in SQL and once
  in Python; the comment links them and both sides are tested.
- The Redis test makes the real client call fail, so it covers `forget_public` itself. It checks the exact key, the returned view and
  the committed status.

## Verification Evidence
- `uv run pytest -q`: 1518 passed, 1 warning (238 s).
- `ruff check .` passed; `ruff format --check .` 278 files formatted; `mypy src tests` no issues in 274 files; `git diff --check` clean.
- Mutations in a scratch copy, on the 2 test files changed by the fixes (44 passed unmodified): trainer status ignored in the job,
  exception for unconfirmed charges removed, `RedisError` no longer caught in `forget_public`. Each one fails exactly 1 test, the
  new one for that behaviour.
- Not run: coverage, k6, `pip-audit`.
- DoD: 12 modified files (this one included) and the new plan file are uncommitted. Commit them before merge.

---

# Re-review: plan commit step, test count and H-1 wording (uncommitted on `61379ae`, worktree `epic-01-012-3`) — 2026-12-31

## Summary
Both Minor document findings of the previous review are fixed. No Critical or Major findings, 1 new Minor in the plan text.
Every gate passes.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- None.

### Minor (Consider)
- [x] **Two plan passages do not reflect the closed notice-job item** - `tasks/TASK-001/writing-plans-plan-epic01-012-3.md`. The "Done"
  table (line 21) omits `src/jobs/identity_jobs.py` and `tests/integration/test_identity_jobs.py` from task 1, and Task 3, step 4
  (line 70) asks for "both open items" in the pull request although only one is still open.
  **Fix:** add the two files to the row, and ask for the one open product owner decision.

### Decision still to confirm
- **Product owner:** a request with an unconfirmed charge stays visible for a deactivated trainer (H-1), unchanged.

### Positive Notes
- The commit steps now name every changed file. The only extra path is `verify-report.md`, which `/verify` updates before the first commit.
- The new H-1 sentence matches the code: `effective_status` plus the trainer check in the job gives the same rule as the `pending` query,
  including overdue rows and unconfirmed charges.
- The recorded count (1518) matches this run. The 1515 in "Plan deltas" of the architecture section is the target of that earlier step.

## Verification Evidence
- `uv run pytest -q`: 1518 passed, 1 warning (225 s).
- `ruff check .` passed; `ruff format --check .` 278 files formatted; `mypy .` no issues in 274 files; `git diff --check` clean.
- `git status --short` compared with the paths in the plan's `git add` commands: no changed file is missing.
- Not run: coverage, k6, `pip-audit`. The mutations of the previous reviews were not repeated.
- DoD: 12 modified files (this one included) and the new plan file are uncommitted. Commit them before merge.

---

# Re-review: plan "Done" table and step 4 (uncommitted on `61379ae`, worktree `epic-01-012-3`) — 2026-12-31

## Summary
The Minor plan finding of the previous review is fixed. No Critical, Major or Minor findings. Every gate passes.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- None.

### Minor (Consider)
- None.

### Decision still to confirm
- **Product owner:** a request with an unconfirmed charge stays visible for a deactivated trainer (H-1), unchanged.

### Positive Notes
- The "Done" table names every changed source, test and spec file, including the notice job and its test.
- Step 4 asks for the one open product owner decision and points to "Open items", which lists the same one.

## Verification Evidence
- `uv run pytest -q`: 1518 passed, 1 warning (223 s), the count recorded in the plan.
- `ruff check .` passed; `ruff format --check .` 278 files formatted; `mypy src tests` no issues in 274 files; `git diff --check` clean.
- `git status --short` compared with the plan's `git add` paths: no changed file is missing. The one extra path is `verify-report.md`,
  which has no change yet; `/verify` updates it before the first commit.
- Not run: coverage, k6, `pip-audit`. The mutations of the earlier reviews were not repeated.
- DoD: 12 modified files (this one included) and the new plan file are uncommitted. Commit them before merge.

---

# Review of the impersonation audit gaps: 01.07#5, 01.07#6 (uncommitted on `38a1e63`, worktree `epic-01-07-audit`) — 2026-12-31

## Summary
Both gaps are closed. The middleware now splits `Authorization` with the same function as `HTTPBearer`, and a refresh of an
impersonation session writes its audit row in the rotation transaction. No Critical or Major findings, 3 Minor. Every gate passes.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- None.

### Minor (Consider)
- [ ] **Reuse of an impersonation refresh token is recorded without the admin** - `src/services/sessions.py:199-205`
  (`_handle_consumed`; the code predates this change). A probe that presents a consumed impersonation token after the grace window
  gets `401 REFRESH_REUSE_DETECTED`, and the `refresh.reuse_detected` row has `actor_user_id` = target and `act_user_id` = NULL.
  The security event points at the target user only. The admin can still be found through the family id.
  **Fix:** pass `act_user_id=row.act_user_id` to `self._audit.record(...)` and assert it in a test.
- [ ] **Refused refreshes are specified but not tested** - `tests/e2e/test_impersonation_audit.py`. `api-designer-spec.md:382` says
  that a refused refresh writes no `impersonation.request` row and carries no header. No new test checks this for a closed session
  or for reuse. **Fix:** add one test for each case.
- [ ] **The request metadata shape is built in two places** - `src/api/impersonation.py:73` and `src/api/v1/auth/routes.py:151`.
  Both write `{"method": ..., "path": ...}` by hand, and the rows must keep the same shape. **Fix:** one small helper in `src/api`,
  used by both.

### Decision to confirm
- **Product owner:** a refused refresh of an impersonation session leaves no `impersonation.request` row (plan, "Rules that follow
  from B"). An access token of a closed session is treated differently: the middleware audits that request and then it is rejected.
  BR-010 says "audits every request". The plan's reason, that error responses have no verified `act`, is not exact: for a known token
  the `refresh_tokens` row holds `act_user_id`.

### Positive Notes
- One parser removes the cause of the bypass, not only the double-space case.
- Rotation and audit row commit together: if the row fails, the presented token stays usable, and a test proves it past the 5 s grace window.
- The grace replay is audited too, and an ordinary refresh has a test against extra rows.

## Verification Evidence
- `uv run --no-sync pytest -q`: 1525 passed, 1 warning (230 s), the count recorded in the plan.
- `ruff check .` passed; `ruff format --check .` 278 files formatted; `mypy src tests` no issues in 274 files; `git diff --check` clean.
- FastAPI 0.168.0 source read: `HTTPBearer.__call__` uses `get_authorization_scheme_param`.
- Mutations in a scratch copy: the old header parser fails 3 tests; removing the refresh audit row fails 3 tests.
- Not run: coverage, k6, `pip-audit`.
- DoD: 11 modified files (this one included) and the new plan file are uncommitted. Commit them before merge.

---

# Re-review of the impersonation audit gaps: 01.07#5, 01.07#6 (uncommitted on `38a1e63`, worktree `epic-01-07-audit`) — 2026-12-31

## Summary
The 3 Minor findings of the previous review are fixed, and each fix is held by a test. No Critical or Major findings, 1 new Minor
(documentation). Every gate passes.

## Previous findings
- [x] **Admin on the reuse event:** `src/services/sessions.py:202` passes `act_user_id=row.act_user_id`. It stays NULL for ordinary families.
- [x] **Refused refreshes:** one test for a closed session and one for reuse, in `tests/e2e/test_impersonation_audit.py`.
- [x] **Metadata shape:** `get_request_metadata` in `src/api/deps.py:89` is used by the middleware and by the refresh route.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- None.

### Minor (Consider)
- [ ] **The plan does not match the code after the fixes** - `tasks/TASK-001/writing-plans-plan-epic01-07-audit.md:309,385`.
  It still builds the metadata dict in the route and expects 1525 tests (1518 + 7). The code uses `get_request_metadata` and the suite
  has 1527. The `act_user_id` on `refresh.reuse_detected` is not mentioned either.
  **Fix:** use the helper in the snippet, set the count to 1527 (1518 + 9), and add the reuse row's `act_user_id` to line 29.

### Decision to confirm (still open)
- **Product owner:** a refused refresh of an impersonation session leaves no `impersonation.request` row, while BR-010 says "audits
  every request". The new tests fix the current behaviour, so a different decision also changes them. Reuse is now attributable
  to the admin through its own row; a refused refresh of a closed session still leaves no audit row.

### Positive Notes
- The reuse test checks both sides: the admin is on the security event, and no extra `impersonation.request` row appears.
- The service takes `request_metadata` as a plain mapping, so it does not depend on Starlette.

## Verification Evidence
- `uv run pytest -q`: 1527 passed, 1 warning (243 s).
- `ruff check .` passed; `ruff format --check .` 278 files formatted; `mypy src tests` no issues in 274 files; `git diff --check` clean.
- Mutations in a scratch copy, `test_impersonation_audit.py` only (15 passed unmodified): no `act_user_id` on the reuse row fails 1 test;
  an audit row on refused refreshes fails 2; a wrong `path` in the helper fails 5.
- Not run: coverage, k6, `pip-audit`.
- DoD: 12 modified files (this one included) and the new plan file are uncommitted. Commit them before merge.

---

# Third review of the impersonation audit gaps: 01.07#5, 01.07#6 (plan file update, uncommitted on `38a1e63`, worktree `epic-01-07-audit`) — 2026-12-31

## Summary
The Minor plan finding of the previous review is fixed: the plan now describes the code as it is. No Critical, Major or Minor
findings. Every gate passes.

## Previous findings
- [x] **Plan and code differ:** the plan uses `get_request_metadata`, expects 1527 tests (1518 + 9), and records `act_user_id` on
  `refresh.reuse_detected` in the rules and in Task 2.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- None.

### Minor (Consider)
- None.

### Decision to confirm (still open)
- **Product owner:** a refused refresh of an impersonation session leaves no `impersonation.request` row, while BR-010 says "audits
  every request". A different decision changes the code, the plan, `api-designer-spec.md` and the two refused-refresh tests.

### Positive Notes
- The plan's code blocks are the implemented code, so it can be used as a record of the change.

## Verification Evidence
- Script comparison of the plan's 17 Python and Markdown blocks with `src`, `tests` and `specs`: 16 are identical. The other one is the
  test import list, which the plan tells the reader to merge into an existing import.
- The line numbers for `test_auth_service_sessions.py` are correct at `38a1e63`. `-k refresh` selects 6 tests, as Task 2 expects
  (4 failing first and 2 guards; the failing state was not re-run).
- `uv run pytest -q`: 1527 passed, 1 warning (221 s).
- `ruff check .` passed; `ruff format --check .` 278 files formatted; `mypy .` no issues in 274 files.
- Not run: coverage, k6, `pip-audit`. The mutations of the earlier reviews were not repeated.
- DoD: 12 modified files (this one included) and the new plan file are uncommitted. The `git add` commands in the plan do not include
  this findings file; add it to the docs commit.

---

# Review of the last gaps: 01.07#4, 01.08#2, 01.13#7 (`22c57df..d5f2325`, worktree `epic-01-last-gaps`) — 2026-12-31

## Summary
01.07#4 and 01.08#2 are correct. 01.13#7 works for a single erasure of ASCII addresses, but two reproduced defects leave an erased
address in the database: concurrent erasures overwrite each other's redaction, and Python `lower()` is used where the database decides
identity. No Critical, 2 Major, 4 Minor. Every gate passes, so the current tests do not cover either Major.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- [x] **Concurrent writes bring erased text back** - `src/repositories/erasure.py:214` (`rewrite_reasons`). The reason is read without a
  lock, rewritten in Python and written back whole. If another transaction changed the row in between, its change is lost.
  Reproduced twice: (1) A and B are erased at the same time and a third user's reason says "duplicate of A and B": both erasures
  succeed and A's address is still there; (2) `scrub_reasons` sets a reason to `NULL` and a concurrent `rewrite_reasons` restores the text (D-10).
  **Fix:** add `.order_by(model.id).with_for_update()` to the select. PostgreSQL then re-reads the row after waiting, and one lock
  order lowers the deadlock risk between two erasures. Add a race test for case 1.
- [x] **Regression: invites to some non-ASCII addresses are no longer erased** - `src/services/erasure.py:112-120, 181-188`. The keys come
  from Python `lower()`, then are compared with CITEXT and PostgreSQL `lower()`. The two differ for some letters (final sigma,
  dotted capital I). With `ΟΔΟΣ@example.com` and `İpek@example.com` as the current address, `share_links.target_email` survives the
  erasure; both cases pass on `22c57df`. `EmailStr` accepts and keeps these addresses. `emails_held_by_others`,
  `cancel_email_changes_to` and `rewrite_reasons` compare the same way. This is the identity mismatch that 01.08#2 removes.
  **Fix:** keep the stored spelling and let the database compare: CITEXT equality for invites and held addresses, and
  `func.lower()` on both sides for the token payload and the reasons. Make `held` return the matching input address, so that
  Python does not compare case. The regex needs the stored spelling too. Add a parametrized test with both addresses.

### Minor (Consider)
- [x] **Redaction misses an address followed directly by text** - `src/services/erasure.py:277`. `ann@example.com.Duplicate` and
  `ann@example.com- dup` stay unredacted, because `.` plus a letter and `-` count as part of a longer domain. The first is ambiguous;
  the second is not. **Fix:** use `(?!\w|-\w|\.\w)` for the end, and add the first form to the accepted residual risk.
- [x] **The same `casefold()` mismatch remains in the email change request** - `src/services/email_change.py:76` (not in this diff). A user
  at `strasse@example.com` who asks for `straße@example.com` gets a success answer and no email, although the database treats them as
  two addresses. Found by reading, not run. **Fix:** compare in the database, as `is_addressed_to` does.
- [x] **An address can stay in another user's history** - `src/repositories/erasure.py:231`. If X replaced address A and Y registered it
  later, erasing Y deletes only Y's history rows, so A stays in X's row. Found by reading, not run. It is also X's former address, so
  keeping it may be right, but `specs/MANIFEST.md` says erasure "removes every known address". **Fix:** list it under "Erasure limits".
- [x] **Audit action repeated as a literal** - `src/repositories/erasure.py:185` repeats `_AUDIT_REDEEMED` from
  `src/services/registration.py:44`. If one changes, erasure silently stops finding old invite addresses. **Fix:** share one constant.

### Decision to confirm (still open)
- **DPO:** `user_email_history` is new personal data with no retention limit before erasure, and addresses replaced before migration 0011
  are recovered only from redeemed coach invites. Both are in the specs; put them in the PR description.

### Positive Notes
- `DISCLOSED_CODES` is shared by the route class and OpenAPI, so the behaviour and the documented codes cannot drift apart.
- The invite check stays before the account lookup, so registration still does not reveal whether an account exists.
- An earlier address now held by another account keeps its invites, and a test covers it.
- Migration 0011 grants the app role only `SELECT, INSERT, DELETE`.

## Verification Evidence
- `uv run pytest -q`: 1550 passed, 1 warning (230 s).
- `ruff check .` passed; `ruff format --check .` 280 files formatted; `mypy src tests` no issues in 276 files.
- Temporary probe tests in a scratch copy (PostgreSQL 16, `en_US.utf8`; not committed): two concurrent `erase()` calls, with a 0.5 s pause
  added after the rewrite to widen the window, left A's address; the scrub race and both non-ASCII cases failed as described. On
  `22c57df` the three non-ASCII cases (`ÄRZTE@` included) passed.
- Not run: coverage, k6, `pip-audit`.
- DoD: the branch was clean before this review; this findings file is the only uncommitted change.

---

# Review of the erasure fixes (uncommitted on `d5f2325`, worktree `epic-01-last-gaps`) — 2026-12-31

## Summary
All 2 Major and 4 Minor findings of the previous review are fixed. The new tests for both Majors, the `casefold()` finding and the
redaction finding fail on the old code. No Critical, no Major, 4 Minor. Every gate passes. The four Minors were reproduced with
temporary tests; none was introduced by these fixes.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- None.

### Minor (Consider)
- [x] **Two concurrent erasures can still deadlock** - `src/services/erasure.py:127-134`. `rewrite_reasons` locks status changes, then
  impersonation sessions; `scrub_reasons` then goes back to status changes. Reproduced: a reason about A quotes B, and an impersonation
  reason quotes both. One erasure fails with `deadlock detected`, which nothing translates, so the admin should get a 500. It rolls back, so
  no data is lost and a retry works. The code before the fix deadlocks too.
  **Fix:** take one `pg_advisory_xact_lock` at the start of the `erase` transaction, before any row lock (`availability.py:36` already uses
  one). Erasures then run one at a time. Tried in a scratch copy: it fixes this finding and the next one.
- [x] **A concurrent erasure misses the other one's ledger reason** - `src/repositories/erasure.py:216`. While A is being erased with the
  reason "dup of <B's address>", its `user_erasures` row is not committed, so B's erasure cannot see it and row locks do not help.
  Reproduced: both succeed and B's address stays in the ledger until retention ends. **Fix:** the same lock; otherwise list it under
  "Erasure limits".
- [x] **Password reset still compares with `casefold()`** - `src/services/auth.py:164` (not in this diff). `İpek@example.com` and
  `ipek@example.com` are one address in the database, but not after `casefold()`. Reproduced: a user stored as the first who types the
  second gets the usual success answer and no email. **Fix:** use the new `UserRepository.has_email(user.id, email)`, and add a test.
- [x] **One unredacted form is not documented** - `src/services/erasure.py:278`. `ann@example.com-dup` (hyphen, then a letter) is not redacted.
  It is ambiguous, like `.Duplicate`, but `specs/architect-architecture.md` lists only the dot form. **Fix:** add the hyphen form there.

### Decision to confirm (still open)
- **DPO:** the `user_email_history` retention question from the previous review is unchanged; put it in the PR description.

### Positive Notes
- The database now decides address identity in every erasure query; Python keeps the stored spelling.
- The race test pauses a real erasure at a fixed point instead of relying on timing, and fails when only the row lock is removed.
- `SHARE_LINK_REDEEMED_ACTION` is shared by its writer and its reader.

## Verification Evidence
- `uv run pytest -q`: 1556 passed, 1 warning (231 s).
- `ruff check .` passed; `ruff format --check .` 281 files formatted; `mypy src tests` no issues in 277 files.
- Scratch copy, new tests in the four changed or added test files: with the old `erasure.py` (service and repository) and
  `email_change.py`, 5 failed and 39 passed; with only `.order_by().with_for_update()` removed, 1 failed (the race test) and 43 passed.
- Scratch copy, temporary probes (not committed): all 4 Minors reproduced. With the advisory lock added, both concurrency probes, the race
  test and `test_admin_erasure.py` passed.
- Not run: coverage, k6, `pip-audit`.
- DoD: the fixes are uncommitted (12 modified files, this one included, and the new `tests/integration/test_erasure_reason_races.py`).

---

# Review of the 4 Minor erasure fixes (uncommitted on `d5f2325`, worktree `epic-01-last-gaps`) — 2026-12-31

## Summary
All 4 Minor findings of the previous review are fixed. The advisory lock is the first statement of the `erase` transaction, so two
erasures can no longer deadlock or miss each other's text. No Critical, no Major, 2 new Minor. Every gate passes.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- None.

### Minor (Consider)
- [x] **A reason saved during an erasure can keep the address, and this is not documented** - `src/services/erasure.py:126`,
  `specs/architect-architecture.md:1042`. The advisory lock covers erasures only. If an admin deactivates user T, or starts an
  impersonation, with a reason that quotes A while A is being erased, that row is not committed yet, so `rewrite_reasons` cannot see it and
  the address stays. "Erasure limits" lists this window only for email changes. Found by reading, not run. An admin can also type the
  address after the erasure, so a code fix has little value. **Fix:** add reasons to that sentence in the limits.
- [x] **The row lock in `rewrite_reasons` is now redundant and untested** - `src/repositories/erasure.py:229-231`. Existing reasons are
  changed only by erasures, and those now run one at a time. With `.order_by(model.id).with_for_update()` removed, all 32 tests in the
  changed test files still pass. The comment describes a concurrent writer that no longer exists. **Fix:** remove the lock and its comment,
  or keep it and say that it is a second safeguard behind `lock_erasures`.

### Decision to confirm (still open)
- **DPO:** the `user_email_history` retention question from the earlier reviews is unchanged; put it in the PR description.

### Positive Notes
- The password hash is computed before the transaction, so the global lock is not held during Argon2 work.
- The deadlock and ledger tests pause a real erasure at a fixed point, and both fail when the advisory lock is removed.
- `has_email` is now the one rule for both the password reset and the email change request.

## Verification Evidence
- `uv run pytest -q`: 1559 passed, 1 warning (243 s).
- `ruff check .` passed; `ruff format --check .` 281 files formatted; `mypy src tests` no issues in 277 files.
- Scratch copy, 32 tests in `test_erasure_reason_races.py`, `test_email_change_service.py` and `test_erasure_redaction.py`, one fix reverted
  at a time: no advisory lock, 2 failed; `casefold()` in the password reset, 1 failed; old end-of-address pattern, 1 failed; no row lock,
  0 failed.
- Not run: coverage, k6, `pip-audit`.
- DoD: the fixes are uncommitted (13 modified files, this one included, and the new `tests/integration/test_erasure_reason_races.py`).

---

# Review of the 2 Minor erasure fixes (uncommitted on `d5f2325`, worktree `epic-01-last-gaps`) — 2026-12-31

## Summary
Both Minor findings of the previous review are fixed. Removing the row lock is safe: only `erase` changes an existing reason, and erasures
run one at a time. No Critical, no Major, no Minor. Every gate passes.

## Issues Found

### Critical (Must Fix)
- None.

### Major (Should Fix)
- None.

### Minor (Consider)
- None.

### Decision to confirm (still open)
- **DPO:** the `user_email_history` retention question from the earlier reviews is unchanged; put it in the PR description.

### Positive Notes
- Admin status changes and impersonation starts only insert reasons. Closing or expiring an impersonation session updates `ended_at` and
  `end_reason` only, so it cannot bring an erased reason back.
- With the row lock gone, all 3 race tests depend on the advisory lock. Before, only 2 of them failed without it.
- "Erasure limits" now covers a reason saved during an erasure and one typed afterwards.

## Verification Evidence
- `uv run pytest -q`: 1559 passed, 1 warning (254 s).
- `ruff check .` passed; `ruff format --check .` 281 files formatted; `mypy src tests` no issues in 277 files.
- Scratch copy, `test_erasure_reason_races.py`: 3 passed unchanged; 3 failed with the `lock_erasures()` call removed.
- Not run: coverage, k6, `pip-audit`.
- DoD: the fixes are uncommitted (13 modified files, this one included, and the new `tests/integration/test_erasure_reason_races.py`).
