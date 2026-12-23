# Code Review: TASK-003 (P3 admin phase)

This file holds the current status, then the reviews, newest first: commit `0d6c598`, commit `edb54f0`, the R1-R3 and R5 fixes,
the re-review of the M1-M6 fixes and the original review.

# Current status (2026-12-23)

This section supersedes the statuses, counts and verification figures below.

| Finding | Status |
|:---|:---|
| M1-M4, M6 | Fixed (`6a17b00`) |
| M5 child login erasure | Interim, **open for the DPO**: `409 CHILD_LOGIN_ERASURE_UNSUPPORTED`, nothing is changed. A child's data cannot be erased on its own; only parent erasure removes it, which also erases the parent. Listed under "Open" in `specs/architect-architecture.md` |
| n1 ineffective test | Fixed (`6a17b00`) |
| n2 status read before hashing | Fixed (`6a17b00`) |
| R1 password replaced during `login` or `change_password` | Fixed: the verified hash is compared under the row lock |
| R2 409 missing from OpenAPI | Fixed |
| R3 unclear 409 message | Fixed |
| R5 stale review records | Fixed by this section |
| n3-n5, m1-m9 | Open |
| S1 audit reason for a login racing erasure | Fixed: a hash mismatch counts as `bad_password` only on an active account. Re-reviewed in `edb54f0` |
| S2 R4 missing from this table | Open: the R4 text was never saved to this file |
| S3 OpenAPI test location | Fixed: moved to `tests/e2e/test_admin_erasure.py` |
| T1 audit reason untested when the password is replaced during `login` | Fixed: the race test asserts `bad_password`; with `password_ok = False` removed it now fails |
| T2 nesting in `login` | Open (optional) |

# Review of commit `0d6c598` (2026-12-23)

Reviewed: `edb54f0..0d6c598` on `feature/task-003-p3-admin`: one test assertion and two task documents. No source change.

## Summary

T1 is closed. The new assertion fails when `password_ok = False` is removed from `login`, and passes on the committed code. The
review and verification records match the code.

Counts: Critical 0, Major 0 new (M5 still open for the DPO), Minor 0 new. S2, T2, n3-n5 and m1-m9 are still open.

## Issues Found

### Critical (Must Fix)

None.

### Major (Should Fix)

None new.

### Minor (Consider)

None new.

### Positive Notes

- The assertion compares the full list of reasons, so a missing or duplicate audit row also fails it.
- Both outcomes of the locked re-check in `login` (`inactive_account` and `bad_password`) now have a race test for the audit reason.

## Verification Evidence

Run at `0d6c598` with a clean worktree, before this section was added.

| Check | Result |
|:---|:---|
| `uv run pytest -q -rxXs --cov` | 357 passed, 1 warning (17.40 s); 98% total coverage, `services/auth.py` 98% |
| `uv run ruff check .` | All checks passed |
| `uv run ruff format --check .` | 157 files already formatted |
| `uv run mypy .` | Success, 153 source files |
| `TODO/FIXME/HACK` in `src` | None |
| Mutation (scratch copy, full suite): `password_ok = False` removed | 1 failed, 356 passed: `['inactive_account'] == ['bad_password']` in the T1 test |

Not verified: behaviour against a real Redis, and CI (none is configured).

# Review of commit `edb54f0` (2026-12-23)

Reviewed: `0aa4671..edb54f0` on `feature/task-003-p3-admin`, mainly the S1 fix in `AuthService.login` and its tests.

## Summary

The S1 fix is correct. A login that races an erasure or a deactivation is audited as `inactive_account`, and the strict xfail is gone.
No regression was found. One branch of the new code has no test for its audit reason (T1).

Counts: Critical 0, Major 0 new (M5 still open for the DPO), Minor 2 new (T1, T2); S2 is still open.

## Issues Found

### Critical (Must Fix)

None.

### Major (Should Fix)

None new.

### Minor (Consider)

- [x] **T1. The audit reason for a password replaced during `login` is not tested.** `src/services/auth.py:108`,
  `tests/integration/test_account_status_races.py:156`.
  Removing `password_ok = False` leaves all 357 tests green, although an active account would then be audited as `inactive_account`.
  This is the counterpart of S1, and `audit_log` is append-only.
  **Fix:** in `test__login__password_replaced_during_password_check_gets_no_tokens`, assert
  `await _login_failure_reasons(migrated_engine, target) == ["bad_password"]`.
  **Closed (2026-12-23):** the assertion was added after this review. The description and evidence here refer to `edb54f0`.

- [ ] **T2. The success path of `login` is nested three levels deep.** `src/services/auth.py:91-109`.
  GOLDEN-PRINCIPLES prefers early returns, and the reason depends on `password_ok` being reassigned after it was verified.
  **Fix (optional):** move the body of the success branch to a private method that runs inside the caller's transaction. Do not raise
  inside the block: `_record_login_failure` opens its own transaction after it.

### Positive Notes

- Status is checked before the hash under the row lock, in the same order as `change_password`.
- The failure is still recorded in its own transaction after the lock is released, so the raise cannot roll the audit row back.
- The race test asserts the full list of reasons for both admin actions, so a duplicate audit row would also fail it.

## Verification Evidence

Run at `edb54f0` with a clean worktree.

| Check | Result |
|:---|:---|
| `uv run pytest -q -rxXs --cov` | 357 passed, 0 xfailed, 1 warning (16.56 s); 98% total coverage, `services/auth.py` 98% |
| `uv run ruff check .` | All checks passed |
| `uv run ruff format --check .` | 157 files already formatted |
| `uv run mypy .` | Success, 153 source files |
| `TODO/FIXME/HACK` in `src` | None |
| Mutation: hash mismatch sets `bad_password` whatever the status (S1 reintroduced) | The erase race test fails, as expected |
| Mutation: `password_ok = False` removed | **All 357 tests pass (T1)** |
| Mutation: `login` hash comparison removed | Its race test fails, as expected |
| Mutation: `change_password` hash comparison removed | Its race test fails, as expected |

Mutations ran against the full suite in a scratch copy, not in the repository. Not verified: behaviour against a real Redis, and CI
(none is configured).

# Review of the R1-R3 and R5 fixes (2026-12-23)

Reviewed: uncommitted changes on `feature/task-003-p3-admin` (base `0aa4671`): 3 source files, 2 test files, 2 task documents.

## Summary

R1, R2 and R3 are fixed. R5 is fixed except for one gap (S2). No critical or major issue was found in this change. It has one small
side effect: a login that races an erasure is now audited with the wrong reason (S1). M5 stays open for the DPO.

Counts: Critical 0, Major 0 new (M5 still open), Minor 3 (S1-S3).

## Issues Found

### Critical (Must Fix)

None.

### Major (Should Fix)

None new. M5 is unchanged: interim 409, DPO decision needed.

### Minor (Consider)

- [x] **S1. A login that races an erasure is audited as `bad_password`.** `src/services/auth.py:94`, `:107`.
  Erasure replaces the password hash as well as the status, so the new comparison sets `password_ok = False`, and
  `_record_login_failure` checks that before the status. Reproduced: the reason is `bad_password` now and was `inactive_account` at
  `6a17b00`. A racing deactivation is still recorded correctly. The client response and token safety are not affected; only the
  audit row is wrong, and `audit_log` is append-only.
  **Fix:** on the locked path, let a non-active status take priority over a hash mismatch, and assert the audit reason in
  `test__login__account_disabled_during_password_check_gets_no_tokens`.

- [ ] **S2. R4 is missing from the status table.** `tasks/TASK-003/code-reviewer-findings.md`, "Current status".
  The table lists R1, R2, R3 and R5. The review that raised R1-R5 was never saved to this file, so neither the content nor the
  status of R4 can be recovered from the repository.
  **Fix:** add a row for R4 with its description and status (open, declined or not applicable).

- [x] **S3. The admin OpenAPI test is in the auth session test file.** `tests/e2e/test_auth_session_routes.py:246`.
  It checks `DELETE /admin/users/{user_id}`.
  **Fix:** move it to `tests/e2e/test_admin_erasure.py`.

### Positive Notes

- The verified hash is copied before the locked re-read. `populate_existing` refreshes the same ORM object, so comparing against `user.password_hash`
  would always match. The code comment explains this and the tests detect it.
- The comparison runs under `FOR UPDATE`, the lock that password reset, setup and erasure also take. Either the replacement commits
  first and the stale request is refused, or the login commits first and the reset revokes its tokens.
- `change_password` checks the status before the hash, so a disabled account still gets `UNAUTHENTICATED`.
- The 409 message says that nothing was changed and what the admin should do next.

## Verification Evidence

Run in the worktree, including the uncommitted changes.

| Check | Result |
|:---|:---|
| `uv run pytest -q -rxXs --cov` | 357 passed, 1 warning (15.31 s); 98% total coverage, `services/auth.py` 98% |
| `uv run ruff check .` | All checks passed |
| `uv run ruff format --check .` | 157 files already formatted |
| `uv run mypy .` | Success, 153 source files |
| `TODO/FIXME/HACK` in `src` | None |
| Mutation: `login` hash comparison removed | Its race test fails, as expected |
| Mutation: `change_password` hash comparison removed | Its race test fails, as expected |
| Mutation: compare against the refreshed ORM object | Both race tests fail, as expected |
| Mutation: code removed from the route's OpenAPI responses | The OpenAPI test fails, as expected |
| Uncommitted task files | 7 modified files; the DoD Minimum tier needs them committed |

Mutations and the S1 probe ran in a scratch copy, not in the repository. Not verified: behaviour against a real Redis, and CI
(none is configured).

# Re-review of the M1-M6 fixes (2026-12-23)

Reviewed: uncommitted changes on `feature/task-003-p3-admin` (base `7e81e32`): 8 source files, 5 test files.

## Summary

M1, M2, M3, M4 and M6 are fixed as reported. The new tests for them fail on the old code and pass on the new code, with one
exception (n1). No new critical or major issue was found. M5 is still open and is the only major issue left: erasing
a child login returns `200` but keeps the child's profile data.

Counts: Critical 0, Major 1 (M5, open), Minor 5 new (n1-n5). m1-m9 were outside the fix scope and stay open.

## Status of the major findings

| Finding | Status | Evidence |
|:---|:---|:---|
| M1 impersonation start lock | Fixed | `get_for_update` on the target; race test with two connections. The deactivate variant uses the same lock but has no test of its own |
| M2 slug in `audit_log` | Fixed | Metadata removed; column scan after erasing a trainer provisioned through the API finds nothing |
| M3 Redis error after commit | Fixed in the three places named | Shared `invalidate_after_commit`; tests for erase and PATCH. See n3 for the other callers |
| M4 `PATCH /me` against erasure | Fixed | Row lock plus `ACTIVE` check; race test. `PlayerService.create` and `update` take the same lock |
| M5 child login erasure | **Open** | `xfail(strict=True)` test; needs a spec owner or DPO decision |
| M6 database outage | Fixed for connect failures | `OSError` caught, 5 s connect timeout, closed-port test. See n4 for stalled connections |

## Issues Found

### Critical (Must Fix)

None.

### Major (Should Fix)

- [ ] **M5 (open). Erasing a child login keeps the child's profile data.** `src/services/erasure.py:90`. Details are in the original review.
  The question is recorded only in this file and in a test marker; the "Open" list in `specs/architect-architecture.md:473` does not mention it.
  **Fix:** get the decision, and add the question to that list now. If the feature must ship before the decision, a temporary `409` is safer
  than a `200` that overstates what was erased.

### Minor (Consider)

- [ ] **n1. One new test does not test the fix.** `tests/integration/test_profile_write_guards.py:51`
  (`test__update_dependent__erased_owner_is_not_found`). It passes a random player id, so `_owned` returns `NOT_FOUND` with or without the
  lock. Confirmed: it passes on the old code.
  **Fix:** create a dependent owned by the deleted user and update that one.

- [ ] **n2. Two older writers in `AuthService` still act on a status they read before hashing.** `src/services/auth.py:90` and `:238`.
  Both reproduced by committing the admin action during the password hash step:
  - `change_password` locks the user but does not check status, so an erased user gets a new, user-chosen password hash in place of the unusable one.
    Login stays blocked by `status = deleted`.
  - `login` does not lock. A user deactivated in that window still gets tokens. Requests are refused while the user is inactive, but the refresh
    family is live again after reactivation, although deactivation should have revoked all families.

  Rated minor: the window is one password hash long, the caller must know the password, and neither gives access while the account is disabled.
  **Fix:** in the second transaction of both methods, call `get_for_update` and require `ACTIVE`.

- [ ] **n3. Six other cache invalidations after commit can still return 500.** `src/services/auth.py:173, 183, 223, 252`,
  `src/services/trainer_players.py:80`, `src/services/players.py:189`. By reading, not reproduced. `setup` is the worst case: the one-time token is consumed
  and the issued tokens are lost, so the user must log in instead. These callers are older than this change.
  **Fix:** use `invalidate_after_commit` there too. Note that `get_principal` reads Redis without a fallback, so the helper covers only a failure
  during the request; in a full Redis outage authenticated requests fail earlier.

- [ ] **n4. A stalled database connection still hangs the audit write.** `src/db/session.py:20`. The new timeout covers connecting only.
  Reproduced with a proxy that stops forwarding: the pre-ping on a pooled connection was still waiting after 15 s, when the probe stopped. The handler does not run,
  so fail-closed holds, but the client does not get the `503`.
  **Fix:** wrap `_record_request` in `asyncio.timeout(...)`; the resulting `TimeoutError` is already caught. An engine-wide `command_timeout` would also
  limit worker jobs and any app query, so it needs a separate decision.

- [ ] **n5. Test files are named after the review, not the behaviour.** `tests/e2e/test_admin_review_findings.py`,
  `tests/integration/test_erasure_concurrency_findings.py`. The names lose meaning once the findings are closed.
  **Fix:** move the tests into `test_admin_erasure.py`, `test_impersonation_audit.py` and `test_erasure_race.py`.

### Positive Notes

- The race tests pause the writer at a fixed point and use two real connections, so they do not depend on lucky timing to reach the gap.
- `invalidate_after_commit` replaces a copied `try/except` and catches only `RedisError`.
- The new locks take the user row first, the same order as erasure. Reading the changed paths showed no new deadlock.
- The M5 test accepts both proposed resolutions and is strict, so it will fail visibly once the behaviour changes.

## Verification Evidence

Run in the worktree, including the uncommitted changes.

| Check | Result |
|:---|:---|
| `uv run pytest -q -rxXs` | 348 passed, 1 xfailed (M5), 1 warning (13.87 s) |
| `uv run ruff check .` | All checks passed |
| `uv run ruff format --check .` | 156 files already formatted |
| `uv run mypy src tests` | Success, 152 source files |
| `TODO/FIXME/HACK` in `src` | None |
| New tests against the old source (scratch copy) | 10 fail as expected; `test__update_dependent__erased_owner_is_not_found` passes (n1) |
| Database refuses connections with `57P03` or `53300` | Raised as `SQLAlchemyError`, so the middleware catches it |
| Probes for n2 and n4 | Reproduced in a scratch copy, not in the repository |
| Uncommitted task files | All fixes, new tests and `tasks/TASK-003/` are uncommitted; the DoD Minimum tier needs them committed |

Not verified: coverage percentage, behaviour against a real Redis, and trigram index usage with `EXPLAIN`.

---

# Original review (2026-12-23)

Reviewed: branch `feature/task-003-p3-admin` at `7e81e32` against `origin/development` (`eabff83`), 58 files.
Date: 2026-12-23

## Summary

The design is followed closely, the layering is clean, and all gates are green. No critical issues. Six major issues
remain, mostly in erasure: personal data can survive a successful erasure in four ways (two deterministic, two by race),
and two failure paths return the wrong result when Redis or Postgres is unavailable. The suite does not cover any of these.

Counts: Critical 0, Major 6, Minor 9.

"Reproduced" means a throwaway probe against the real Postgres test container showed the behaviour. The probes are not in the repository.

## Issues Found

### Critical (Must Fix)

None.

### Major (Should Fix)

- [x] **M1. Impersonation start does not lock the target.** `src/services/impersonation.py:55`.
  `start` uses `get_by_id`, but architecture D-05 says `get_for_update` on the target serialises deactivate, reactivate, erase
  and impersonation start. Reproduced by committing the other operation between the status check and the insert:
  - Erase: the user is `deleted`, but a new session row keeps its free-text `reason` (including the email) and `ended_at` is
    `NULL`. `scrub_reasons` has already run, so the text stays (D-10, FR-024).
  - Deactivate: the user is `inactive` with an open session and an unrevoked refresh family. Requests are rejected while the
    user is inactive, but the session becomes usable again if the user is reactivated before it expires.

  **Fix:** use `self._users.get_for_update(target_id)`. Add a race test like `test_erasure_race.py`.

- [x] **M2. The trainer slug is written to append-only `audit_log` and survives erasure.** `src/services/admin.py:180`.
  `trainer.created` stores `metadata={"slug": ...}`. Erasure replaces `trainer_profiles.slug` because it can identify a
  person, but the audit copy cannot be scrubbed. Reproduced: provision with slug `john-smithson`, erase, and the scan still finds it in
  `audit_log.metadata`. This is the problem D-10 solved for reasons, and it breaks the `AuditService` rule "ids, codes and
  field names only". Existing rows cannot be repaired by the app role, so fix this before the first deployment.
  **Fix:** drop `slug` from the metadata; `target_id` already identifies the trainer. Extend the erasure scan test to a trainer created
  through the provisioning endpoint and search for slug, business name and personal names.

- [x] **M3. A Redis error after commit turns a completed erasure into a 500.** `src/services/erasure.py:118`; same pattern
  at `src/services/admin.py:141`.
  D-08 correction 3 was applied only to `_set_active`. Reproduced: erase returns `500`, and the retry returns
  `409 ALREADY_ERASED`, so the admin never receives `legal_retention_until`. `PATCH` with `email_verified` also returns `500` after commit.
  **Fix:** move the `try/except RedisError` and warning log into one shared best-effort helper and use it in all three places.

- [x] **M4. `PATCH /me` can write personal data back into an erased profile.** `src/services/profile.py:21-31`, exposed by
  the new erasure.
  `update_me` loads the user without a lock and does not check status. Reproduced: with erasure committing between load and
  flush, the user is `deleted` and `profiles.phone` holds the new value. `PlayerService.create` and `update` have the same shape
  (by reading, not reproduced); they have no routes yet.
  **Fix:** in `update_me`, take `get_for_update(user_id)` and require `ACTIVE`. Apply the same owner lock in `PlayerService`
  before its routes ship.

- [ ] **M5. Erasing a child login directly leaves the child's profile data.** `src/services/erasure.py:90`, `:174-184`.
  Only profiles **owned** by the target are anonymised. A child's profile is owned by the parent and linked by
  `login_user_id`. Reproduced: `DELETE` on the child returns `200` with `erased_dependent_count: 0`, while
  `player_profiles.display_name` keeps the name. `birth_date`, `school` and `emergency_contact` are not touched either. The spec does not define this case.
  **Fix:** needs a decision from the spec owner or DPO: (a) also anonymise the profile where `login_user_id = target`, or
  (b) reject with a 409 that points to the parent. Until then, a `200` overstates what was erased.

- [x] **M6. A real database outage bypasses the `503 AUDIT_UNAVAILABLE` path.** `src/api/impersonation.py:34`.
  The middleware catches only `SQLAlchemyError`. asyncpg connection failures can surface as `OSError` or `TimeoutError`,
  which SQLAlchemy does not wrap. Reproduced with an unreachable database: `500 INTERNAL_ERROR` after about 60 s. The
  handler does not run, so fail-closed holds, but the contract is broken in the main case it was written for. The existing test
  raises `SQLAlchemyError` from a mock and cannot detect this.
  **Fix:** catch `(SQLAlchemyError, OSError)` (`TimeoutError` is a subclass of `OSError`), set a short asyncpg connect
  timeout, and add a test with an engine that points to a closed port.

### Minor (Consider)

- [ ] **m1. Deactivate can deadlock with a concurrent refresh.** `src/services/admin.py:258`, `src/services/sessions.py` (`rotate`).
  Refresh locks the token row and then needs `FOR KEY SHARE` on the user; deactivate locks the user and then updates the
  token. Reproduced: Postgres aborted the deactivation with `deadlock detected`, which the API returns as a 500. It rolls back cleanly and a
  retry works. Password reset has the same older pattern. By reading, impersonation exit (session, then tokens) and
  deactivate or erase (tokens, then session) also use opposite orders.
  **Fix:** use one lock order (user, session, tokens), or retry once on SQLSTATE `40P01`.

- [ ] **m2. A NUL byte in the directory search returns 500, and the error log contains the search text.**
  `src/api/v1/admin/routes.py:84`, `src/db/session.py:16`. `?query=%00ab` raises `DataError`. The logged exception includes
  the SQL parameters, so any failing statement can put emails into logs; key-based redaction does not reach exception text.
  **Fix:** reject control characters in `query`, and pass `hide_parameters=True` to `create_async_engine`.

- [ ] **m3. `DELETE /admin/users/{id}?reason=` puts free text in the URL.** `src/api/v1/admin/routes.py:245`. The spec
  allows it, but URLs are normally recorded by access logs and proxies, which contradicts D-10 ("never in logs").
  **Fix:** remove the query form from the spec and the route; keep the body.

- [ ] **m4. Audit rows for impersonated actions are incomplete.** `src/services/auth.py:115`, `:246`, `:275`.
  `auth.logout`, `auth.context_switched` and `user.password_changed` name the target as actor without `act_user_id`. The first
  two can be matched to `impersonation.request` by `request_id`; `user.password_changed` passes no `ctx`, so it cannot.
  Also, closing sessions through deactivate or erase (`close_for_targets`) writes no `impersonation.ended` row, unlike exit and the sweeper.
  **Fix:** carry `act` in `RequestContext` and let `AuditService.record` fill it. Audit the sessions closed by `close_for_targets`.

- [ ] **m5. Logout does not close an impersonation session.** `src/services/auth.py:110`. It revokes the refresh family,
  but the access token keeps working until it expires and the session stays open until the sweeper runs.
  **Fix:** close the session when the family has `act_user_id`.

- [ ] **m6. OpenAPI responses are incomplete.** `src/api/v1/admin/routes.py:67`. `require_admin` can raise
  `403 PASSWORD_CHANGE_REQUIRED`, but no admin route lists it. Deactivate and reactivate omit `VALIDATION_ERROR` and repeat
  two codes already in `_COMMON_ERRORS`. The TASK-002 review raised the same class of issue.

- [ ] **m7. The sweeper issues one UPDATE per session.** `src/jobs/identity_jobs.py` (`expire_impersonation_sessions`). Up to
  500 `revoke_family` calls run in one transaction. **Fix:** add `revoke_families(family_ids, now)` with one `IN` update.

- [ ] **m8. Migration 0004 builds indexes on existing tables without `CONCURRENTLY`.**
  `src/db/migrations/versions/0004_admin_phase.py`. The three indexes on `users` and `profiles` block writes during the build.
  This has no practical effect on an empty database. **Fix:** if data exists at rollout, build them in a separate autocommit migration.

- [ ] **m9. Small cleanups.** `AdminUserSummary` comment says `erase+<uuid>`, the code writes `erased+<uuid>`.
  `src/services/admin.py` is 310 lines with 14 dependencies, and `AdminService.erase` only forwards to `ErasureService`;
  injecting `ErasureService` into the route removes one of each. `_COMMON_ERRORS` is defined after the first route, which repeats its codes.

### Positive Notes

- `get_open` binds the session to family, admin and target, and re-checks that the admin is still an active super_admin on every request and refresh.
- Impersonation cannot extend itself: successors inherit the expiry and access tokens are capped at the session end.
- `get_for_update` before the occupancy count, plus `FOR SHARE` on link creation, closes the R-02 race. A test with two real connections proves it.
- The erasure test scans every text column in the schema, so new tables are covered automatically.
- LIKE wildcards are escaped, the erasure hash uses a separate HKDF key, and retention is stored per row and purged.

## Verification Evidence

Run in the worktree at `7e81e32` during this review.

| Check | Result |
|:---|:---|
| `uv run pytest -q` | 337 passed, 1 warning (13.69 s) |
| `uv run ruff check .` | All checks passed |
| `uv run ruff format --check .` | 152 files already formatted |
| `uv run mypy src tests` | Success, 148 source files |
| `TODO/FIXME/HACK` in `src` | None |
| Coverage percentage | Not measured |
| Probes for M1-M6, m1, m2 | All reproduced |
| Uncommitted task files | `tasks/TASK-003/` (plan and this review) is untracked; the DoD Minimum tier needs it committed |

Not verified: trigram index usage with `EXPLAIN` on 10 000 users (NFR-003, listed as manual in the architecture spec), and behaviour against a real Redis (tests use `fakeredis`).
