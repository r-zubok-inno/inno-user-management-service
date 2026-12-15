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
