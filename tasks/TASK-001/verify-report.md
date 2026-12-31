## Verification Report

**Tier:** Standard
**Date:** 2026-12-15
**Branch:** development
**Scope:** PATCH /me null-guard detail assertion tightened to compare the full details payload.

| # | Check | Status | Details |
|---|-------|--------|---------|
| 1 | Uncommitted changes | WARN | 5 modified files (specs/api-designer-spec.md, src/api/v1/me/schemas.py, tasks/TASK-001/code-reviewer-findings.md, tasks/TASK-001/verify-report.md, tests/e2e/test_me_routes.py); commit is a next step |
| 2 | File naming | PASS | tasks/TASK-001 and specs/ files all skill-prefixed (or README/MANIFEST) |
| 3 | Context Summary present | PASS | Emitted in chat |
| 4 | Tests | PASS | `uv run pytest -q`: 233 passed, 1 warning (InsecureKeyLengthWarning in test JWT key) |
| 5 | Lint | PASS | `ruff check .`: all checks passed |
| 6 | Format | PASS | `ruff format --check .`: 123 files already formatted |
| 7 | Types | PASS | `mypy .`: no issues in 119 source files |
| 8 | Coverage | PASS | TOTAL 97%; src/api/v1/me/schemas.py 97% |
| 9 | OWASP | PASS | Change is validation/test only; no new injection, auth or secret surface |

**Result:** PASS (0 blocking issues)

### Recommendations
- Commit the working tree, then proceed to /finishing-branch.

---

## Verification Report: Task 14 `/me/players` CRUD

**Tier:** Standard
**Date:** 2026-12-23
**Branch:** feature/epic-01-p2 (uncommitted; 0 commits ahead of `development`, 26 behind)

| # | Check | Status | Details |
|---|-------|--------|---------|
| 1 | Uncommitted changes | FAIL | 4 modified files plus untracked `players.py`, `player_schemas.py`, `test_me_players.py`; this report adds `verify-report.md` |
| 2 | File naming | PASS | `tasks/` and `specs/` files are skill-prefixed (README/MANIFEST exempt) |
| 3 | Context Summary | PASS | Provided in chat |
| 4 | Tests | PASS | `uv run pytest`: 250 passed, 1 warning; `test_me_players.py` alone: 21 passed |
| 5 | Lint | PASS | `ruff check .`: all checks passed |
| 6 | Format | PASS | `ruff format --check .`: 126 files already formatted |
| 7 | mypy | PASS | `mypy .`: no issues in 122 source files |
| 8 | Coverage | PASS | 98% total; `players.py` routes and `player_schemas.py` 100%, `services/players.py` 99% |
| 9 | OWASP review | WARN | Ownership, auth and unknown-field rejection on top-level bodies are tested. Input validation gap in `EmergencyContact` (below). `.env` ignored and untracked. Manual review, not exhaustive |
| 10 | Review against GOLDEN-PRINCIPLES | WARN | Reviewed; 1 code Major from the third review is still open |

**Result:** FAIL (automated gates pass; not ready to merge)

### Blocking Issues
- Work is uncommitted on a stale base. The third review found that the `providers.py` and `router.py` hunks do not apply to `development` (not re-tested here). Commit, merge `development`, keep both sides, rerun the gates.
- `EmergencyContact` (`src/api/v1/me/player_schemas.py:14`) is a plain `BaseModel`: blank `name`/`phone` are accepted and unknown keys are dropped. Confirmed by reading the code; the reviewer reproduced it over HTTP.

### Recommendations (non-blocking, still open from review)
- `specs/api-designer-spec.md` PATCH row: Query cell lacks `allow_duplicate: bool = false`.
- OpenAPI `responses=` lists omit the auth error codes.
- NUL character in a text field returns 500 (reproduced by the reviewer, not re-probed here).
- Absent `emergency_contact` is stored as JSON `null` (reviewer finding, not re-probed here).

---

## Verification Report: Task 14 `/me/players`, pre-commit re-check

**Tier:** Standard
**Date:** 2026-12-23
**Branch:** feature/epic-01-p2 (uncommitted on `0d0220d`; 26 commits behind `origin/development`)

| # | Check | Status | Details |
|---|-------|--------|---------|
| 1 | Uncommitted changes | N/A (expected) | Pre-commit check: 5 modified and 3 untracked files before this append |
| 2 | File naming | PASS | `tasks/` and `specs/` files are skill-prefixed (README/MANIFEST exempt) |
| 3 | Context Summary | PASS | Provided in chat |
| 4 | Tests | PASS | 253 passed, 1 warning (JWT test key length) |
| 5 | Lint | PASS | `ruff check .`: all checks passed |
| 6 | Format | PASS | `ruff format --check .`: 126 files formatted |
| 7 | mypy | PASS | `mypy .`: no issues in 122 source files |
| 8 | Coverage | PASS | 98% total; `me/players.py` and `me/player_schemas.py` 100%, `services/players.py` 99% |
| 9 | OWASP review | PASS | `EmergencyContact` gap closed: blank name/phone and unknown keys return 422 and store nothing (POST and PATCH tested). Ownership, anonymous and child-login paths tested. `.env` ignored, none tracked. Manual review, not exhaustive |
| 10 | GOLDEN-PRINCIPLES review | PASS | No blocking deviations in the new code |

**Result:** PASS for commit (0 blocking issues)

### Merge with `origin/development` (tested on a scratch copy)
- Conflicts in 4 files: `src/api/providers.py`, `src/api/v1/router.py`, `tasks/TASK-001/code-reviewer-findings.md`, `tasks/TASK-001/verify-report.md`.
- Resolution: keep both sides in all four. In `providers.py`/`router.py`, then run `ruff check --fix` and `ruff format` (import order).
- With the two code files resolved that way: 387 passed, ruff and format clean, mypy no issues in 156 source files. The task docs were not resolved there.

### Non-blocking, carried over from review
- `specs/api-designer-spec.md` PATCH row: Query cell lacks `allow_duplicate: bool = false`.
- OpenAPI `responses=` lists omit auth error codes.
- NUL character in a text field returns 500; absent `emergency_contact` stored as JSON `null` (not re-probed here).

---

## Verification Report: Task 14 `/me/players`, R-01 tests

**Tier:** Standard
**Date:** 2026-12-23
**Branch:** feature/epic-01-p2 (`7e864b2` plus 2 uncommitted files)

| # | Check | Status | Details |
|---|-------|--------|---------|
| 1 | Uncommitted changes | FAIL | `tests/e2e/test_r01_super_admin_forbidden.py`, `code-reviewer-findings.md`; this report adds `verify-report.md` |
| 2 | File naming | PASS | `tasks/` and `specs/` files are skill-prefixed (README/MANIFEST exempt) |
| 3 | Context Summary | PASS | Provided in chat |
| 4 | Tests | PASS | `uv run pytest`: 393 passed, 1 warning |
| 5 | Lint | PASS | `ruff check .`: all checks passed |
| 6 | Format | PASS | `ruff format --check .`: 160 files formatted |
| 7 | mypy | PASS | `mypy .`: no issues in 156 source files |
| 8 | Coverage | PASS | 99% total; `me/players.py` and `me/player_schemas.py` 100%, `services/players.py` 98% |
| 9 | OWASP review | FAIL | NUL in `school` on `POST /me/players` raises `DataError`; child name, contact name and phone appear in the logs (probed on a scratch copy of HEAD with fake data) |
| 10 | GOLDEN-PRINCIPLES review | PASS | No blocking deviations seen |

**Result:** FAIL (1 code blocker, plus uncommitted files)

### Blocking Issues
- Personal data in error logs (A09). Set `hide_parameters=True` in `create_engine` (`src/db/session.py`), reject `\x00` in `StrictRequest` including nested models, and test both. `hide_parameters` hides SQL parameters only; check that the driver message carries no values.
- Commit the R-01 tests and task docs.

### Closed since the post-merge review
- R-01 obligation: the five `/me/players` routes return 403 to a direct super_admin, and the impersonated create is audited.

### Non-blocking, still open from review
- `EmergencyContactOut` can 500 a read on a malformed stored row; DELETE can 500 after commit on a Redis failure; absent `emergency_contact` stored as JSON `null`; spec and OpenAPI `responses=` gaps (not re-probed here).

---

## Verification Report: pre-commit, NUL rejection, hidden SQL parameters, R-01 tests

**Tier:** Standard
**Date:** 2026-12-23
**Branch:** feature/epic-01-p2 (`7e864b2` plus uncommitted changes)

| # | Check | Status | Details |
|---|-------|--------|---------|
| 1 | Uncommitted changes | PENDING | Expected before commit: 8 modified files, 1 untracked (`tests/unit/test_request_nul_characters.py`, must be staged) |
| 2 | File naming | PASS | `tasks/` and `specs/` files are skill-prefixed (README/MANIFEST exempt) |
| 3 | Context Summary | PASS | Provided in chat |
| 4 | Tests | PASS | `uv run pytest`: 400 passed, 1 warning |
| 5 | Lint | PASS | `ruff check .`: all checks passed |
| 6 | Format | PASS | `ruff format --check .`: 161 files formatted |
| 7 | mypy | PASS | `mypy .`: no issues in 157 source files |
| 8 | Coverage | PASS | 99% total; `common/schemas.py`, `admin/routes.py`, `me/players.py` 100% |
| 9 | OWASP review | PASS | All request models inherit `StrictRequest`; both free-text query parameters use `NoNulStr`; e2e covers 422 for NUL, unit test covers `hide_parameters` |
| 10 | GOLDEN-PRINCIPLES review | PASS | No blocking deviations in the diff |

**Result:** PASS (ready to commit)

### Blocking Issues
- None.

### Non-blocking
- `hide_parameters` hides SQL parameters only. A driver message (for example PostgreSQL `DETAIL: Key (...)` on an unhandled integrity error) can still carry values into logs (not probed).
- `specs/api-designer-spec.md` does not mention the NUL rule.
- Earlier minor review findings remain open (not re-probed).

---

## Verification Report: DB error exposure tests

**Tier:** Standard
**Date:** 2026-12-23
**Branch:** feature/epic-01-p2 (`3359a83` plus uncommitted files; 3 ahead of local `development`, 0 behind)

| # | Check | Status | Details |
|---|-------|--------|---------|
| 1 | Uncommitted changes | FAIL | `tests/integration/test_db_error_exposure.py` (untracked), `code-reviewer-findings.md`; this report adds `verify-report.md` |
| 2 | File naming | PASS | `tasks/` and `specs/` files are skill-prefixed (README/MANIFEST exempt) |
| 3 | Context Summary | PASS | Provided in chat |
| 4 | Tests | PASS | `uv run pytest --cov=src`: 401 passed, 2 xfailed (strict), 1 warning |
| 5 | Lint | PASS | `ruff check .`: all checks passed |
| 6 | Format | PASS | `ruff format --check .`: 162 files formatted |
| 7 | mypy | PASS | `mypy .`: no issues in 158 source files |
| 8 | Coverage | PASS | 99% total; new test file covers the `create_engine` error output |
| 9 | OWASP review | WARN | A09: the two xfail cases show driver messages (constraint `DETAIL`, asyncpg argument value) still carry row values. Accepted as Minor in the review of `3359a83`; it found no HTTP path (not re-probed here) |
| 10 | GOLDEN-PRINCIPLES review | PASS | No blocking deviations in the new test file |

**Result:** FAIL on the DoD Minimum only (uncommitted files); all automated gates pass

### Blocking Issues
- Commit the new test and the task docs.

### Non-blocking, open
- Driver messages can carry personal data into logs. The strict xfails will fail the suite once this is fixed, so remove the markers then.
- Other Minor findings in `code-reviewer-findings.md` were not re-probed.

---

## Verification Report: DB error xfails narrowed, log output asserted

**Tier:** Standard
**Date:** 2026-12-23
**Branch:** feature/epic-01-p2 (`c679516` plus uncommitted changes; 4 ahead of local `development`, 0 behind)

| # | Check | Status | Details |
|---|-------|--------|---------|
| 1 | Uncommitted changes | FAIL | Modified: `tests/integration/test_db_error_exposure.py`, `tasks/TASK-001/code-reviewer-findings.md`; this report modifies `verify-report.md` |
| 2 | File naming | PASS | `tasks/` files are skill-prefixed (README exempt) |
| 3 | Context Summary | PASS | Provided in chat |
| 4 | Tests | PASS | `uv run pytest --cov=src`: 402 passed, 4 xfailed (strict), 1 warning |
| 5 | Lint | PASS | `ruff check .`: all checks passed |
| 6 | Format | PASS | `ruff format --check .`: 162 files formatted |
| 7 | mypy | PASS | `mypy .`: no issues in 158 source files |
| 8 | Coverage | PASS | 99% total; no production code changed since `c679516` |
| 9 | OWASP review | WARN | A09: the four xfail cases (constraint detail and argument type, app and server log) show that driver messages still carry row values |
| 10 | GOLDEN-PRINCIPLES review | PASS | No blocking deviations in the changed test file |

**Result:** FAIL on the DoD Minimum only (uncommitted files); all automated gates pass

### Blocking Issues
- Commit the test change and the task docs.

### Non-blocking, open
- Driver messages can carry personal data into logs.
- The server-log case imitates uvicorn with a direct `uvicorn.error` call; a real uvicorn process and the arq worker log path are not tested.
- The review findings for `c679516` are still unchecked in `code-reviewer-findings.md`; only the xfail finding is addressed by this change. The others were not re-probed.

---

## Verification Report: server-log cases read the configured uvicorn handler

**Tier:** Standard
**Date:** 2026-12-23
**Branch:** feature/epic-01-p2 (`757924a` plus uncommitted changes; 5 ahead of local `development`, 0 behind)

| # | Check | Status | Details |
|---|-------|--------|---------|
| 1 | Uncommitted changes | FAIL | Modified: `tests/integration/test_db_error_exposure.py`, `tasks/TASK-001/code-reviewer-findings.md`; this report modifies `verify-report.md` |
| 2 | File naming | PASS | `tasks/` and `specs/` files are skill-prefixed (README/MANIFEST exempt) |
| 3 | Context Summary | PASS | Provided in chat |
| 4 | Tests | PASS | `uv run pytest -q --cov=src`: 402 passed, 4 xfailed (strict), 1 warning |
| 5 | Lint | PASS | `ruff check .`: all checks passed |
| 6 | Format | PASS | `ruff format --check .`: 162 files already formatted |
| 7 | mypy | PASS | `mypy .`: no issues in 158 source files |
| 8 | Coverage | PASS | 99% total; no production code changed |
| 9 | OWASP review | WARN | A09: the four xfail cases show that driver messages still carry row values into logs |
| 10 | GOLDEN-PRINCIPLES review | PASS | No blocking deviations in the changed test file |

**Result:** FAIL on the DoD Minimum only (uncommitted files); all automated gates pass

**Mutation probe (scratch copy, not in the repository):** with a redacting formatter on the `uvicorn` handler, both server-log leak cases report XPASS(strict) and fail the run; the app-log cases stay XFAIL. This closes the formatter blind spot from the review of `757924a`.

### Blocking Issues
- Commit the test change and the task docs.

### Non-blocking, open
- Driver messages can carry personal data into logs.
- The server-log case configures uvicorn's `LOGGING_CONFIG` but does not run a real uvicorn process; the arq worker log path is not tested.
- The formatter finding is still unchecked in `code-reviewer-findings.md`. Other earlier findings were not re-probed.

---

## Verification Report: driver messages redacted in database errors

**Tier:** Standard
**Date:** 2026-12-23
**Branch:** feature/epic-01-p2 (`c064e94` plus uncommitted changes; 6 ahead of local `development`, 0 behind)

| # | Check | Status | Details |
|---|-------|--------|---------|
| 1 | Uncommitted changes | PENDING | Expected, commit not requested in this run: 4 modified files, untracked `src/db/redaction.py` and `tests/unit/test_db_redaction.py` (both must be staged); this report modifies `verify-report.md` |
| 2 | File naming | PASS | `tasks/` and `specs/` files are skill-prefixed (README/MANIFEST exempt) |
| 3 | Context Summary | PASS | Provided in chat |
| 4 | Tests | PASS | `uv run pytest -q --cov=src`: 410 passed, no xfails, 1 warning (JWT test key length) |
| 5 | Lint | PASS | `ruff check .`: all checks passed |
| 6 | Format | PASS | `ruff format --check .`: 164 files already formatted |
| 7 | mypy | PASS | `mypy .`: no issues in 160 source files |
| 8 | Coverage | PASS | 99% total; `src/db/redaction.py` 100% |
| 9 | OWASP review | PASS | A09: row-value cases now pass as ordinary tests for app and server logs. Manual review, not exhaustive |
| 10 | GOLDEN-PRINCIPLES review | PASS | No blocking deviations in the diff |

**Result:** PASS for commit (0 blocking issues)

### Non-blocking
- `src/db/migrations/env.py` builds its own engine with neither `hide_parameters` nor the listener, so a failing data migration could print row values.
- A real uvicorn process and the arq worker log path were not run. The worker uses `create_engine`, so the listener applies to it.
- Redaction removes the driver's message text, so database errors are diagnosed from the SQLSTATE and schema identifiers only.
- The Minor from the review of `c064e94` (the `logs` fixture does not restore all logging state) is still unchecked; the diff does not change that fixture.

---

## Verification Report: unit test for redaction of the driver error's `.message`

**Tier:** Standard
**Date:** 2026-12-23
**Branch:** feature/epic-01-p2 (`ebf1513` plus uncommitted changes; 7 ahead of local `development`, 0 behind)

| # | Check | Status | Details |
|---|-------|--------|---------|
| 1 | Uncommitted changes | FAIL | Modified: `tests/unit/test_db_redaction.py`, `tasks/TASK-001/code-reviewer-findings.md`; this report modifies `verify-report.md` |
| 2 | File naming | PASS | `tasks/` and `specs/` files are skill-prefixed (README/MANIFEST exempt) |
| 3 | Context Summary | PASS | Provided in chat |
| 4 | Tests | PASS | `uv run pytest -q --cov=src`: 411 passed, 1 warning |
| 5 | Lint | PASS | `ruff check .`: all checks passed |
| 6 | Format | PASS | `ruff format --check .`: 164 files already formatted |
| 7 | mypy | PASS | `mypy .`: no issues in 160 source files |
| 8 | Coverage | PASS | 99% total; no production code changed |
| 9 | OWASP review | PASS | The diff adds a test and review notes only; no new input, auth or secret surface |
| 10 | GOLDEN-PRINCIPLES review | PASS | No blocking deviations in the test diff |

**Result:** FAIL on the DoD Minimum only (uncommitted files); all automated gates pass

**Mutation probe (scratch copy, not in the repository):** with the two `.message` lines removed from `_overwrite_text`, the new test fails (1 failed, 2 passed).

### Blocking Issues
- Commit the test and the task docs.

### Non-blocking, open
- Connection errors lose their explanation in the logs (review of `ebf1513`).
- `src/db/migrations/env.py` builds its engine without `hide_parameters` or the listener (review of `ebf1513`).
- The `.message` finding is covered by this test but still unchecked in `code-reviewer-findings.md`.
- A real uvicorn process and the arq worker log path were not run.

---

## Verification Report: Task 15 child-trainer links

**Tier:** Standard
**Date:** 2026-12-23
**Branch:** feature/epic-01-p2-part2 (level with `development` at `b6bae1f`; work uncommitted)

| # | Check | Status | Details |
|---|-------|--------|---------|
| 1 | Uncommitted changes | WARN | 7 modified files before this report, no untracked files; this report adds `verify-report.md` |
| 2 | File naming | PASS | `tasks/` and `specs/` files are skill-prefixed (README/MANIFEST exempt) |
| 3 | Context Summary | PASS | Provided in chat |
| 4 | Tests | PASS | `uv run pytest --cov`: 432 passed, 1 warning |
| 5 | Lint | PASS | `ruff check .`: all checks passed |
| 6 | Format | PASS | `ruff format --check .`: 164 files already formatted |
| 7 | Types | PASS | `mypy .` and `mypy src tests`: no issues in 160 source files |
| 8 | Coverage | PASS | 99% total; `me/players.py` and `player_schemas.py` 100%; `services/players.py` 99% (missed lines 112, 187 are outside the new methods) |
| 9 | OWASP review | PASS | Manual review of the `src` diff: role dependency, child-login block, ownership check, unknown-field rejection, no raw SQL. Not exhaustive |
| 10 | Review against GOLDEN-PRINCIPLES | PASS | Task 15 review in `code-reviewer-findings.md` (0 Critical, 1 Major). Tests added afterwards were not separately reviewed |

**Result:** PASS (0 blocking code issues; commit required before merge)

### Review findings status
- Addressed by new tests, which pass: cross-parent 404 (Major), R-01 entries, `linked_at` refresh, Redis failure, unlink race. Mutation checks were not re-run here.
- Open (Minor): reactivation keeps the old link `source`; `specs/api-designer-spec.md` omits 403 `CHILD_FORBIDDEN` (POST, DELETE) and 422 (POST); one parametrised service test holds two setups.
- Open, existing code: `delete` calls `PrincipalCache.invalidate` directly, so a Redis failure after commit returns 500.

---

## Verification Report: Task 16 child login

**Tier:** Standard
**Date:** 2026-12-23
**Branch:** feature/epic-01-p2-part3 (`aeea27e` plus uncommitted changes; level with local `development`)

| # | Check | Status | Details |
|---|-------|--------|---------|
| 1 | Uncommitted changes | FAIL | 10 modified files (this report makes 11); 4 untracked that must be staged: `src/core/synthetic_email.py`, `src/services/child_login.py`, `tests/integration/test_child_login.py`, `tests/integration/test_child_login_races.py` |
| 2 | File naming | PASS | `tasks/` and `specs/` files are skill-prefixed (README/MANIFEST exempt) |
| 3 | Context Summary | PASS | Provided in chat |
| 4 | Tests | PASS | `uv run pytest -q --cov=src`: 453 passed, 1 warning |
| 5 | Lint | PASS | `ruff check .`: all checks passed |
| 6 | Format | PASS | `ruff format --check .`: 168 files already formatted |
| 7 | mypy | PASS | `mypy .`: no issues in 164 source files |
| 8 | Coverage | PASS | 99% total; `services/child_login.py` 100%, `services/players.py` 99% |
| 9 | OWASP review | FAIL | A01/A07: `POST /me/players/{player_id}/login` does not reject `principal.act`, so an impersonating admin can set a child's password that keeps working after impersonation ends (open Major from the Task 16 review; confirmed by reading `me/players.py` and `deps.py`, not re-probed) |
| 10 | GOLDEN-PRINCIPLES review | PASS | No blocking deviations seen in the `src` diff |

**Result:** FAIL (1 code blocker, plus uncommitted files)

### Blocking Issues
- Reject impersonated calls on the child login route (`403 IMPERSONATION_FORBIDDEN`), update the spec and add a test. The spec owner should confirm; if support staff must keep this ability, audit it with `act_user_id` and request context instead and record the risk as accepted.
- Commit the code, tests and task docs.

### Non-blocking, open from the Task 16 review
- Removed child's username and email stay taken; possible deadlock between removal and child refresh; child impersonation sessions not closed on removal; no specific rate limit on the new route; no password recovery for a child without a real email.
- The new route is still missing from `tests/e2e/test_r01_super_admin_forbidden.py`.
- Tests added after the review (child 403, password inputs, audit rows, row locks) pass; they were not reviewed, and the mutation probes were not re-run.

---

## Verification Report: Task 16 child login (timezone and Redis-failure tests)

**Tier:** Standard
**Date:** 2026-12-23
**Branch:** feature/epic-01-p2-part3 (uncommitted on `aeea27e`)

| # | Check | Status | Details |
|---|-------|--------|---------|
| 1 | Uncommitted changes | FAIL | 15 modified and 4 untracked files (`src/core/synthetic_email.py`, `src/services/child_login.py`, `tests/integration/test_child_login.py`, `test_child_login_races.py`) |
| 2 | File naming | PASS | `tasks/` and `specs/` files are skill-prefixed (README/MANIFEST exempt) |
| 3 | Context Summary | PASS | Provided in chat |
| 4 | Tests | PASS | `uv run pytest`: 457 passed, 1 warning |
| 5 | Lint | PASS | `ruff check .`: all checks passed |
| 6 | Format | PASS | `ruff format --check .`: 168 files already formatted |
| 7 | Types | PASS | `mypy .`: no issues in 164 source files |
| 8 | Coverage | PASS | TOTAL 99%; `child_login.py` 100%, `synthetic_email.py` 100%, `players.py` 99% |
| 9 | OWASP | PASS | Manual review of the diff: ownership checks, child and impersonation blocks, password policy. Open Minor: no route-specific rate limit |
| 10 | Review against GOLDEN-PRINCIPLES | PASS | Task 16 review and follow-up in `code-reviewer-findings.md`: 0 Critical, 0 Major open (not repeated here) |

**New tests checked by mutation** (scratch copy, `test_child_login.py`): hard-coding the child's timezone to `UTC` fails the timezone test; calling the cache directly in `delete` fails the Redis test; restored code: 14 passed.

**Result:** FAIL (1 blocking issue: the work is not committed). All code gates pass.

### Blocking Issues
- Commit the 19 files, including the 4 untracked ones. No code fix is needed.

### Not blocking
- Open Minor review findings: removed child's username/email stay taken; removal/refresh deadlock; child impersonation sessions not closed; no route rate limit; no password recovery without a real email; duplicated impersonation check.
- `specs/api-designer-spec.md` lines 1013 and 1021 still list the route as P4.
- To confirm: the R-01 exception (no child-login creation under impersonation) has no recorded spec-owner confirmation.

---

## Verification Report: Tasks 17-18 availability

**Tier:** Standard
**Date:** 2026-12-23
**Branch:** feature/epic-01-p2-part4 (uncommitted on `4278e55`)

| # | Check | Status | Details |
|---|-------|--------|---------|
| 1 | Uncommitted changes | FAIL | 7 modified and 10 untracked task files, plus this report |
| 2 | File naming | PASS | `tasks/TASK-001` and `specs/` files are skill-prefixed (README/MANIFEST exempt) |
| 3 | Context Summary | PASS | Provided in chat |
| 4 | Tests | PASS | `uv run pytest --cov`: 491 passed, 1 warning (InsecureKeyLengthWarning, JWT test key); race tests 3 passed in each of 5 repeat runs |
| 5 | Lint | PASS | `ruff check .`: all checks passed |
| 6 | Format | PASS | `ruff format --check .`: 178 files already formatted |
| 7 | Types | PASS | `mypy .` and `mypy src tests`: no issues in 174 source files |
| 8 | Coverage | PASS | TOTAL 99%; new availability modules 100% except `src/services/availability.py` 99% (line 91 not run) |
| 9 | OWASP (manual) | PASS | Role and tenant guards, ownership filtered in queries, strict request schema, bound SQL parameters, rows deleted on erasure; no issue found |
| 10 | Self-review vs GOLDEN-PRINCIPLES | PASS | Manual read of new source; review file records 0 Critical |

**Result:** FAIL (1 item: the work is not committed). All code gates pass.

### Blocking Issues
- Uncommitted changes: commit during `/finishing-branch`. No code fix is needed.

### Open items (non-blocking)
- The review's Major (privacy rules without tests): tests for ended links, erasure scope and dependents are present and pass. Mutations were not re-run in this verification.
- Review Minors still open: end time of midnight not expressible; sub-minute times accepted; OpenAPI error lists inaccurate; the six new operations are not in `tests/e2e/test_r01_super_admin_forbidden.py`; `specs/api-designer-spec.md` does not record the `/me/availability` 404, the owner-timezone rule or deletion on erasure.
- No test found for the `max_length=70` limit, the owner timezone in the trainer view, or the 404 when a player has no own profile (line 91).
- Decision P2-D1 (empty week always conflicts): no confirmation from the Epic-02 owner is recorded.

---

## Verification Report: Task 19 share links and public preview

**Tier:** Standard
**Date:** 2026-12-23
**Branch:** feature/epic-01-p2-part5 (uncommitted on `a65a8a9`)

| # | Check | Status | Details |
|---|-------|--------|---------|
| 1 | Uncommitted changes | FAIL | 8 modified files and the new share-link source and test files are untracked; this report adds `verify-report.md` |
| 2 | File naming | PASS | `tasks/` and `specs/` files are skill-prefixed (README/MANIFEST exempt) |
| 3 | Context Summary | PASS | Provided in chat |
| 4 | Tests | PASS | `uv run pytest --cov=src`: 520 passed, 1 warning; `test_erasure_race.py` passed 4/4 in each of 5 repeat runs |
| 5 | Lint | PASS | `ruff check .`: all checks passed |
| 6 | Format | PASS | `ruff format --check .`: 187 files already formatted |
| 7 | Types | PASS | `mypy .`: no issues in 183 source files |
| 8 | Coverage | PASS | 99% total; all new share-link modules 100% |
| 9 | OWASP (manual) | PASS | Role and tenant guards, tenant filter in queries, strict request schema, bound SQL parameters, per-IP limit on the public route. Not exhaustive |
| 10 | Review against GOLDEN-PRINCIPLES | PASS | Task 19 review: 0 Critical, 0 Major |

**Mutation probe** (44 tests in 4 files, all passing unmodified): removing the trainer role guard (6 failed), the public rate limit (1), `ua_hash` (1), `logo_url` (1) or the trainer lock on create (3) is now detected.

**Result:** FAIL (1 item: the work is not committed). All code gates pass.

### Blocking Issues
- Commit the work, including the untracked files. No code fix is needed.

### Open items (non-blocking, from the Task 19 review)
- Redundant `refresh` on create; incomplete OpenAPI error lists; spec and plan out of step with the code (including what Task 21 must add). Not re-probed here.
- To confirm: unlimited `player_static` links per trainer; retention of `share_link_events` hashes (DPO); email disclosure through `409 COACH_ALREADY_ASSIGNED`.

---

## Verification Report: Task 20 coaches

**Tier:** Standard
**Date:** 2026-12-23
**Branch:** feature/epic-01-p2-part6 (uncommitted on `2cd937f`)

| # | Check | Status | Details |
|---|-------|--------|---------|
| 1 | Uncommitted changes | PENDING | Expected before commit: 9 modified files before this report, 8 untracked source and test files (must be staged) |
| 2 | File naming | PASS | `tasks/` and `specs/` files are skill-prefixed (README/MANIFEST exempt) |
| 3 | Context Summary | PASS | Provided in chat |
| 4 | Tests | PASS | `uv run pytest --cov`: 556 passed, 1 warning |
| 5 | Lint | PASS | `ruff check .`: all checks passed |
| 6 | Format | PASS | `ruff format --check .`: 195 files already formatted |
| 7 | Types | PASS | `mypy .`: no issues in 191 source files |
| 8 | Coverage | PASS | 99% total; all coach modules 100% |
| 9 | OWASP (manual) | PASS | Role and tenant guards, tenant filter in queries, strict request schema, bound SQL parameters, per-IP limit on the public route, no `.env` or `secrets/` tracked. Not exhaustive |
| 10 | GOLDEN-PRINCIPLES review | PASS | No blocking deviations in the new source |

**Mutation probe** (scratch copy, 32 tests in the 2 coach test files): each of these is now detected: `update_own` without the user row lock (1 failed), without the status check (1), without the coach row lock (1); route ignoring `is_active` (2), dropping `act` (1), dropping `ctx` (1).

**Result:** PASS for commit (0 blocking code issues). Not ready to merge until committed.

### Open items (non-blocking, from the Task 20 review)
- Public and own-profile responses validate stored certifications with the strict request model, so a malformed stored row would cause a 500 (not re-probed here).
- OpenAPI error lists are incomplete.
- Plan Task 20 and `specs/api-designer-spec.md` are out of step with the code.

---

## Verification Report: Task 21 `POST /auth/register`

**Tier:** Standard
**Date:** 2026-12-23
**Branch:** feature/epic-01-p2-part7 (uncommitted on `a540fe4`)

| # | Check | Status | Details |
|---|-------|--------|---------|
| 1 | Uncommitted changes | WARN | Before this report: 16 modified and 4 untracked files; the commit is still to be made |
| 2 | File naming | PASS | `tasks/TASK-001` and `specs/` files are skill-prefixed (README/MANIFEST exempt) |
| 3 | Context Summary | PASS | Provided in chat |
| 4 | Tests | PASS | `uv run pytest`: 612 passed, 1 warning |
| 5 | Lint | PASS | `ruff check .`: all checks passed |
| 6 | Format | PASS | `ruff format --check .`: 199 files already formatted |
| 7 | Types | PASS | `mypy .`: no issues in 195 source files |
| 8 | Coverage | PASS | Total 99%; `services/registration.py` 98%, auth `routes.py` 100%; `jobs/worker.py` is omitted by config |
| 9 | OWASP review | PASS | Manual, of the `src` diff: bad bearer token is never treated as anonymous, 10/min per IP limit, one 404 for unusable codes, parameterised queries, job payload carries a user id only. Not exhaustive |
| 10 | GOLDEN-PRINCIPLES | N/A | Not reviewed separately in this run; see the Task 21 code review |

**Mutation check** (scratch copy, full suite per change): the tests now fail when any of these is removed: coach email match in `redeem`, password-change gate, `ACTIVE` check, `act_user_id` (service and route), cache invalidation (all, and child login), welcome job registration.

**Result:** PASS (0 blocking issues)

### Open, non-blocking
- Four items of the review's Major finding still have no test (suite stays at 612 passed when each is broken): email target checked before account lookup, coach sending `player_profile_ids`, 100-character name cut, `last_login_at`.
- Code review Minor findings were not re-probed here: trainer/trainer deadlock, hash before unknown-code 404, coach `redeem` retry returns 404, OpenAPI 201 union, incomplete spec status list.
- Full-tier checks (CI, PR description) were not run.

---

## Verification Report: Task 22 redemption races and trainer redeem deadlock

**Tier:** Standard
**Date:** 2026-12-24
**Branch:** feature/epic-01-p2-part8 (uncommitted on `b235583`)

| # | Check | Status | Details |
|---|-------|--------|---------|
| 1 | Uncommitted changes | WARN | DoD item not met until commit: `registration.py`, `test_registration_service.py`, `code-reviewer-findings.md` modified, `test_registration_races.py` untracked, plus this report |
| 2 | File naming | PASS | `tasks/TASK-001` and `specs/` files are skill-prefixed (README/MANIFEST exempt) |
| 3 | Context Summary | PASS | Provided in chat |
| 4 | Tests | PASS | `uv run pytest --cov=src`: 621 passed, 1 warning. Race file run 5 more times: 8 passed each time |
| 5 | Lint | PASS | `ruff check .`: all checks passed |
| 6 | Format | PASS | `ruff format --check .`: 200 files already formatted |
| 7 | Types | PASS | `mypy .`: no issues in 196 source files |
| 8 | Coverage | PASS | 99% total, `services/registration.py` 98% |
| 9 | Caller row lock test | PASS | Scratch copy with `get_for_update` replaced by `get_by_id` in `redeem`: the new two-trainers test fails, the other 7 race tests pass |
| 10 | OWASP review | PASS | Manual review of the diff: non-player, non-coach roles are refused before the link lock and lookup; no new input or auth surface |
| 11 | Review against GOLDEN-PRINCIPLES | N/A | No separate pass in this run; see the Task 22 review in `code-reviewer-findings.md` |

**Result:** PASS (0 blocking issues; commit pending)

### Recommendations (non-blocking, from the Task 22 review)
- `specs/api-designer-spec.md`: the `WRONG_LINK_KIND` row does not describe the new refusal order (trainer or admin with an unknown code now gets 409, not 404).
- The same-email race test asserts only the returned codes.
- The comment in the trainer redeem test reads as if two trainers were racing.

---

## Verification Report: Task 23 email change

**Tier:** Standard
**Date:** 2026-12-24
**Branch:** feature/epic-01-p2-part9 (uncommitted on `e5ff162`)

| # | Check | Status | Details |
|---|-------|--------|---------|
| 1 | Uncommitted changes | FAIL | 15 modified and 4 untracked files, this report included |
| 2 | File naming | PASS | `tasks/` and `specs/` files are skill-prefixed (README/MANIFEST exempt) |
| 3 | Context Summary | PASS | Provided in chat |
| 4 | Tests | PASS | `uv run pytest --cov=src`: 651 passed, 1 warning; `test_email_change_races.py` 6 passed in each of 5 repeat runs |
| 5 | Lint | PASS | `ruff check .`: all checks passed |
| 6 | Format | PASS | `ruff format --check .`: 204 files already formatted |
| 7 | Types | PASS | `mypy .`: no issues in 200 source files |
| 8 | Coverage | PASS | TOTAL 99%; `email_change.py` 99% (line 103 not run) |
| 9 | OWASP (manual) | PASS | Re-authentication, impersonation and child blocks, rate limits, no account oracle at request time, hashed single-use token. Open Minor items below. Not exhaustive |
| 10 | Review against GOLDEN-PRINCIPLES | PASS | Task 23 review: 0 Critical; its 1 Major (missing tests) is now covered |

**Mutation probe** (scratch copy, the `test_email_change*.py` files, 29 passing unmodified): 14 of 15 removed rules are detected, including password reset cancelling a pending change. Not detected: replacing `get_gated_principal` with `get_principal` on `POST /me/email-change`. This has no effect on behaviour, because `forbid_impersonation` on the same route also applies the password-change gate.

**Result:** FAIL (1 blocking issue: the work is not committed). All code gates pass.

### Blocking Issues
- Commit the work, including the 4 untracked files. No code fix is needed.

### Open items (non-blocking, from the Task 23 review)
- `setup` still locks the token before the user; a concurrent `resend_invite` can deadlock it (500).
- Confirm can deadlock with a session refresh.
- The new address stays in `one_time_tokens.payload` after consume or supersede.
- The lock-and-consume sequence is duplicated; the `_consume_locking_owner` docstring says it is shared.
- `specs/api-designer-spec.md` email-change section lacks the 403 codes, the hourly limit and the revocation rules.
- The old address gets no notice of the change (plan open item 9).

---

## Verification Report: Task 24 avatar upload

**Tier:** Standard
**Date:** 2026-12-24
**Branch:** feature/epic-01-p2-part10 (uncommitted on `63fe053`)

| # | Check | Status | Details |
|---|-------|--------|---------|
| 1 | Uncommitted changes | FAIL | 9 modified and 3 untracked files (`src/services/avatars.py`, `tests/e2e/test_avatar.py`, `tests/integration/test_avatar_service.py`); this report adds `verify-report.md` |
| 2 | File naming | PASS | `tasks/` and `specs/` files are skill-prefixed (README/MANIFEST exempt) |
| 3 | Context Summary | PASS | Provided in chat |
| 4 | Tests | PASS | `uv run pytest -q --cov`: 678 passed, 1 warning; `test_erasure_race.py` run 5 more times (see chat) |
| 5 | Lint | PASS | `ruff check .`: all checks passed |
| 6 | Format | PASS | `ruff format --check .`: 207 files already formatted |
| 7 | Types | PASS | `mypy .`: no issues in 203 source files |
| 8 | Coverage | PASS | TOTAL 99%; `services/avatars.py` 97% (lines 50, 65 not run) |
| 9 | OWASP (manual) | WARN | Gated routes, per-user key check, size and magic-byte checks, scan hook. The overlapping-confirm race (below) can let unchecked content be served once a real storage adapter exists |
| 10 | Review against GOLDEN-PRINCIPLES | FAIL | Task 24 review: 2 Major still open in the code |

**Result:** FAIL (automated gates pass; not ready to merge)

### Blocking Issues
- `src/services/avatars.py` `confirm`: the locked block does not check that `avatar_key` is unchanged since the first read, so an overlapping confirm can restore a deleted key and delete the live one (read in code; the reviewer reproduced it, not re-probed here).
- `src/services/avatars.py`: `ObjectStorageError` from `presign_upload`, `describe` or `scan` is not translated, so the client gets 500 instead of the documented 502 (read in code; not re-probed here).
- The work is not committed.

### Open, non-blocking
- OI-03.1 should record that the purge job deletes by the prefix `avatars/{user_id}/`.
- Spec lacks `502` on both routes and still names `ObjectStorage.confirm` (planned in Task 26).
- The new tests' mutation detection was not re-checked in this run.

---

## Verification Report: Task 24 avatar upload, re-run after the fixes and new tests

**Tier:** Standard
**Date:** 2026-12-24
**Branch:** feature/epic-01-p2-part10 (uncommitted on `63fe053`)

| # | Check | Status | Details |
|---|-------|--------|---------|
| 1 | Uncommitted changes | FAIL | 11 modified (this report included) and 3 untracked files: `src/services/avatars.py`, `tests/e2e/test_avatar.py`, `tests/integration/test_avatar_service.py` |
| 2 | File naming | PASS | `tasks/TASK-001` and `specs/` files are skill-prefixed (README/MANIFEST exempt) |
| 3 | Context Summary | PASS | Provided in chat |
| 4 | Tests | PASS | `uv run pytest --cov=src`: 691 passed, 1 warning; avatar service and erasure race files run 5 more times: 35 passed each time |
| 5 | Lint | PASS | `ruff check .`: all checks passed |
| 6 | Format | PASS | `ruff format --check .`: 207 files already formatted |
| 7 | Types | PASS | `mypy .`: no issues in 203 source files |
| 8 | Coverage | PASS | TOTAL 99%; `services/avatars.py` 98% (lines 55, 77 not run) |
| 9 | OWASP (manual) | PASS | Gated routes, per-user key check, size and magic-byte checks, scan hook, stale confirm refused. One Minor item below. Not exhaustive |
| 10 | Review against GOLDEN-PRINCIPLES | PASS | Task 24 re-review: 0 Critical, 0 Major. The tests added after it were read in this run |

**Mutation probe** (scratch copy, `test_avatar_service.py`): removing `populate_existing=True`, the time limit in `_discard`, or the early return for a confirmed key now fails exactly one test each. These close the first three Minor items of the re-review.

**Result:** FAIL (1 blocking issue: the work is not committed). All code gates pass.

### Blocking Issues
- Commit the work, including the 3 untracked files. No code fix is needed.

### Open items (non-blocking)
- The `avatar.storage_failed` log does not say which operation or key failed.
- Two overlapping confirms of one key: a later rejecting scan can delete the live object (read in code, not reproduced).
- OI-03.1 should say that the purge job deletes by the prefix `avatars/{user_id}/`.
- Spec still names `ObjectStorage.confirm` (planned in Task 26).

---

## Verification Report: Task 25 route guards, matrix completeness, 403 error codes

**Tier:** Standard
**Date:** 2026-12-24
**Branch:** feature/epic-01-p2-part11 (HEAD `0d5a250` plus uncommitted changes)

| # | Check | Status | Details |
|---|-------|--------|---------|
| 1 | Uncommitted changes | FAIL | Modified: `tests/e2e/test_permission_matrix.py`, `tests/helpers.py`, `tests/unit/test_route_guards.py`, `tasks/TASK-001/code-reviewer-findings.md`; this report adds `verify-report.md` |
| 2 | File naming | PASS | All `tasks/` and `specs/` files are skill-prefixed (README, MANIFEST, `.task-counter` exempt) |
| 3 | Context Summary | PASS | Provided in chat |
| 4 | Tests | PASS | `uv run pytest --cov`: 866 passed, 1 warning; route guard, matrix and isolation files alone: 175 passed |
| 5 | Lint | PASS | `ruff check .`: all checks passed |
| 6 | Format | PASS | `ruff format --check .`: 210 files already formatted |
| 7 | Types | PASS | `mypy .` and `mypy src tests`: no issues in 206 source files |
| 8 | Coverage | PASS | 99% total; no `src/` change in the working tree, the change is test code |
| 9 | OWASP review | PASS | Manual review of the diff: tests only, no new input, auth or secret surface |
| 10 | GOLDEN-PRINCIPLES review | PASS | Manual review of the diff; test names follow the repository's `test__component__behavior` form |

**Result:** FAIL (1 blocking issue; all automated gates pass)

### Blocking Issues
- The extension of Task 25 is not committed. Commit the four modified files and this report, after the user approves the commit.

### Notes (non-blocking)
- P1 `/admin` routes are excluded from the permission matrix; `test_route_guards.py` requires `require_admin` on them.
- No mutation probes were run here to show that the new checks fail on a bad route.

---

## Verification Report: Task 26 spec, manifest and README updates for P2

**Tier:** Standard, plus the documentation checks of the Full tier that Task 26 is about
**Date:** 2026-12-24
**Branch:** feature/epic-01-p2-part12 (uncommitted changes)
**Scope:** documentation only (`README.md`, `specs/`, `tasks/TASK-001/`); no change in `src/` or `tests/`

| # | Check | Status | Details |
|---|-------|--------|---------|
| 1 | Uncommitted changes | FAIL | Modified: `README.md`, `specs/MANIFEST.md`, `specs/api-designer-spec.md`, `specs/architect-architecture.md`, `tasks/TASK-001/code-reviewer-findings.md`; this report adds `verify-report.md` |
| 2 | File naming | PASS | `tasks/` and `specs/` files are skill-prefixed (README, MANIFEST, `.task-counter` exempt) |
| 3 | Context Summary | PASS | Provided in chat |
| 4 | Tests | PASS | `uv run pytest --cov=src`: 866 passed, 1 warning |
| 5 | Lint | PASS | `ruff check .`: all checks passed |
| 6 | Format | PASS | `ruff format --check .`: 210 files already formatted |
| 7 | Types | PASS | `mypy src tests`: no issues in 206 source files |
| 8 | Coverage | PASS | 99% total; no new code, so no new tests are needed |
| 9 | OWASP review | PASS | Documentation diff only; no code, input or auth change; no secret in the diff |
| 10 | GOLDEN-PRINCIPLES review | N/A | No code change |
| 11 | Specs match the API | FAIL | The Task 26 review's Major finding is still open (below) |
| 12 | TODO/FIXME/HACK in `src/` | PASS | None found |
| 13 | CI checks | N/A | No `.github/workflows` in the repository |
| 14 | Plan Task 26 steps | PASS | `P2-D` ids now present in both specs and the manifest; `git diff --check` clean. The `alembic` commands were not run separately |

**Result:** FAIL (2 blocking issues; all automated gates pass)

### Blocking Issues
- `specs/api-designer-spec.md` contradicts its corrected endpoint sections: line 22 (impersonation row omits `POST /me/email-change`), line 84 (`WRONG_LINK_KIND` omits a non-player on `player_static`, named in the Task 26 list), line 103 (`NOT_AVAILABLE` omits object storage and camp registration), line 1014 (`/me/email-change` roles "any").
- The work is not committed (plan Task 26, step 3). Commit after the fix, with user approval.

### Open items (non-blocking, from the Task 26 review)
- Line 268: the refresh token must belong to the same session family, not only the same user.
- The avatar purge rule does not cover uploads that finish after the purge (10 minute upload URL).
- Line 1036: the error code count is out of date (42 codes).

---

## Verification Report: Task 26 docs, after the spec row fixes

**Tier:** Standard
**Date:** 2026-12-24
**Branch:** feature/epic-01-p2-part12 (uncommitted on `5bf1df5`)

| # | Check | Status | Details |
|---|-------|--------|---------|
| 1 | Uncommitted changes | WARN | 6 modified Markdown files (README, 3 specs, review findings, this report); commit pending |
| 2 | File naming | PASS | `tasks/TASK-001/` and `specs/` files are skill-prefixed (README/MANIFEST exempt) |
| 3 | Context Summary | PASS | Provided in chat |
| 4 | Tests | PASS | `uv run pytest --cov=src`: 866 passed, 1 warning |
| 5 | Lint | PASS | `ruff check .`: all checks passed |
| 6 | Format | PASS | `ruff format --check .`: 210 files already formatted |
| 7 | mypy | PASS | `mypy .`: no issues in 206 source files |
| 8 | Coverage | PASS | 99% total; no code changed, so no new tests needed |
| 9 | OWASP review | N/A | Documentation-only change |
| 10 | GOLDEN-PRINCIPLES review | N/A | No code changed |

**Result:** PASS (0 blocking issues)

### Recommendations (non-blocking)
- 5 minor documentation findings remain open in `code-reviewer-findings.md` ("Task 26 re-review").
- Commit the working tree before creating the PR.

---

## Verification Report: P4 Tasks 1-6 approval tests

**Tier:** Standard
**Date:** 2026-12-24
**Branch:** feature/epic-01-p4-part1 (`b1b43f4` plus uncommitted changes)

| # | Check | Status | Details |
|---|-------|--------|---------|
| 1 | Uncommitted changes | FAIL | Modified: `tests/fakes/purchases.py`, `tests/integration/test_approval_races.py`, `tests/integration/test_approval_service.py`, `code-reviewer-findings.md`. Untracked: `writing-plans-plan-p4.md`. This report adds `verify-report.md` |
| 2 | File naming | PASS | `tasks/` and `specs/` files are skill-prefixed (README/MANIFEST exempt) |
| 3 | Context Summary | PASS | Provided in chat |
| 4 | Tests | PASS | `uv run pytest`: 932 passed, 6 xfailed, 1 warning (JWT test key length). `test_approval_races.py` run 10 more times: 5 passed each time |
| 5 | Lint | PASS | `ruff check .`: all checks passed |
| 6 | Format | PASS | `ruff format --check .`: 222 files formatted |
| 7 | mypy | PASS | `mypy .`: no issues in 218 source files |
| 8 | Coverage | PASS | 99% total; `services/approvals.py` 97% (lines 87, 98, 291, 296 not run), `repositories/approvals.py` 95% |
| 9 | OWASP review | FAIL | Relies on the P4 review of the same `src/` (unchanged since): 3 open major business-logic flaws (A04, insecure design). `src/` was not reviewed again here |
| 10 | GOLDEN-PRINCIPLES review | PASS | Limited to the test diff: no blocking deviation (test names follow the project's `test__component__behavior` form) |

**Result:** FAIL for merge (open major defects, uncommitted files). Automated gates 4-8 pass.

### Strict xfails
`pytest --runxfail` on the three tests: all 6 cases fail on their intended assertion.
- Flag off with an open request: 2 charges possible.
- Flag off with an ended link, no link or an inactive trainer: no `NOT_FOUND`.
- Gateway timeout after charge: the row ends as `denied` or `expired`.

### Blocking Issues
- The three major review findings are open. The review reports that they cannot charge anyone yet (unavailable gateway, no caller of `ApprovalService.request`). The timeout case needs a design decision before the fix.
- Commit the tests and task docs. `git diff --check` reports nothing.

### Recommendations
- Fix flag order and link check in `ApprovalService.request`, then remove the matching xfail markers (strict, so they fail once fixed).
- The 7 minor review findings remain open, except the missing concurrency tests, which this change adds.

---

## Verification Report: P4 unknown-outcome tests

**Tier:** Standard
**Date:** 2026-12-24
**Branch:** feature/epic-01-p4-part1 (`b1b43f4` plus uncommitted changes)

| # | Check | Status | Details |
|---|-------|--------|---------|
| 1 | Uncommitted changes | FAIL | 14 modified files; untracked migration `0006` and `writing-plans-plan-p4.md` |
| 2 | File naming | PASS | `tasks/TASK-001/` and `specs/` files are skill-prefixed (README/MANIFEST exempt) |
| 3 | Context Summary | PASS | Provided in chat |
| 4 | Tests | PASS | `uv run pytest --cov`: 950 passed, 1 warning; no xfail or skip markers. `test_approval_races.py` run 10 more times: 5 passed each time |
| 5 | Lint | PASS | `ruff check .`: all checks passed |
| 6 | Format | PASS | `ruff format --check .`: 223 files already formatted |
| 7 | mypy | PASS | `mypy .`: no issues in 219 source files |
| 8 | Coverage | PASS | 99% total; `services/approvals.py` 98% (lines 97, 108, 320, 342 not run), `repositories/approvals.py` 95% (lines 69-70), `stub_gateways.py` 85% (lines 35, 38, 53, 56, includes the stub `complete` and `cancel`) |
| 9 | OWASP review | FAIL | One major design flaw from the second fix review is still in the code (A04): deny on a marked row is refused, and approve calls `complete` even long after 48 h, so it can make a first charge |
| 10 | GOLDEN-PRINCIPLES review | N/A | Not reviewed separately in this run |

**Result:** FAIL for merge (1 open major defect, uncommitted files). Automated gates 4-8 pass.

### Blocking Issues
- Open major finding in `code-reviewer-findings.md` (second fix review): after an unknown outcome the parent cannot refuse the purchase. It cannot charge anyone today: the stub gateway always answers `502` and nothing calls `ApprovalService.request`.
- The fix, migration `0006`, the tests and the task documents are not committed.

### Recommendations
- Fix the major finding (deny and overdue approve use `PurchaseGateway.cancel`), or record an explicit decision to defer it until an Epic-02/05 adapter is connected.
- Minor findings in `code-reviewer-findings.md` still apply; the missing tests for a failing `cancel`, erasure, impersonation and a repeated unknown outcome are reported as added by this change.
- `/verify` was not able to confirm CI (Full tier); run it before merging to `main`.

---

## Verification Report: P4 failed commit after deny's `cancel`

**Tier:** Standard
**Date:** 2026-12-24
**Branch:** feature/epic-01-p4-part1 (`b1b43f4` plus uncommitted changes)

| # | Check | Status | Details |
|---|-------|--------|---------|
| 1 | Uncommitted changes | FAIL | 14 modified files (this report included); untracked migration `0006` and `writing-plans-plan-p4.md`. `git diff --check` clean before this section |
| 2 | File naming | PASS | `tasks/TASK-001/` and `specs/` files are skill-prefixed (README/MANIFEST exempt) |
| 3 | Context Summary | PASS | Provided in chat |
| 4 | Tests | PASS | `uv run pytest --cov=src`: 961 passed, 1 warning; no xfail or skip markers found. `test_approval_races.py` run 10 more times: 5 passed each time |
| 5 | Lint | PASS | `ruff check .`: all checks passed |
| 6 | Format | PASS | `ruff format --check .`: 223 files already formatted |
| 7 | mypy | PASS | `mypy .`: no issues in 219 source files |
| 8 | Coverage | PASS | 99% total; `services/approvals.py` 99% (lines 97, 108, 372 not run), `repositories/approvals.py` 95% (lines 69-70), `stub_gateways.py` 85% (lines 35, 38, 53, 56) |
| 9 | OWASP review | PASS | Manual, not exhaustive: the fourth fix review has 0 critical and 0 major; the gateway log carries the approval id and error type only |
| 10 | GOLDEN-PRINCIPLES review | PASS | Limited to the approval diff: no blocking deviation. `_apply` length and parameter count stay as an open minor finding |

**Result:** FAIL on the DoD Minimum only (uncommitted files); gates 4-8 pass.

### Blocking Issues
- Commit the fix, migration `0006`, the tests and the task documents (untracked files must be staged).

### Non-blocking, open (fourth fix review, 5 minor)
- A cancelled approval stays `pending` although it can never be approved; decide before an Epic-02/05 adapter is connected.
- The port does not say how `cancel` reports "not charged"; same timing.
- `_apply` mixes deny settlement with the general flow.
- The charge marker stays set on an `approved` row.
- Two texts are out of date (`writing-plans-plan-p4.md`, `models/approvals.py` comment).
- CI and other Full-tier checks were not run.

---

## Verification Report: P4 Task 7, parent notice for blocked child share links

**Tier:** Standard
**Date:** 2026-12-24
**Branch:** feature/epic-01-p4-part2 (uncommitted on `506fc53`)

| # | Check | Status | Details |
|---|-------|--------|---------|
| 1 | Uncommitted changes | PENDING | Expected before commit: 10 modified files before this report, none untracked. `git diff --check` clean |
| 2 | File naming | PASS | `tasks/` and `specs/` files are skill-prefixed (README, MANIFEST, `.task-counter` exempt) |
| 3 | Context Summary | PASS | Provided in chat |
| 4 | Tests | PASS | `uv run pytest --cov=src`: 971 passed, 1 warning |
| 5 | Lint | PASS | `ruff check .`: all checks passed |
| 6 | Format | PASS | `ruff format --check .`: 223 files already formatted |
| 7 | Types | PASS | `mypy .` and `mypy src tests`: no issues in 219 source files |
| 8 | Coverage | PASS | 99% total; `registration.py` 98% (lines 155, 272, 323, 340 not run, none in the new notice code); `notify_parent_share_link_blocked` covered |
| 9 | OWASP (manual) | PASS | No new route or input. Notice throttled per child, skipped under impersonation; DB engine hides and redacts parameters in logged errors. Not exhaustive |
| 10 | GOLDEN-PRINCIPLES review | PASS | No blocking deviations seen in the diff |

**Result:** PASS for commit (0 blocking issues; item 1 closes on commit)

### Open items (non-blocking)
- Re-review Minor: `RegistrationService.redeem` is long and nested one level deeper.
- The `OSError` re-review Minor is closed by the `os_error` test case (passed in this run), but its box in `code-reviewer-findings.md` is still unchecked.

---

## Verification Report: P4 Tasks 8-10 (branding), with SVG sanitiser and logo publish failure tests

**Tier:** Standard
**Date:** 2026-12-24
**Branch:** feature/epic-01-p4-part3 (uncommitted on `ddcf9e8`)

| # | Check | Status | Details |
|---|-------|--------|---------|
| 1 | Uncommitted changes | FAIL | 19 modified and 10 untracked files, all uncommitted; `git diff --check` clean |
| 2 | File naming | PASS | `tasks/` and `specs/` files are skill-prefixed or README/MANIFEST |
| 3 | Context Summary present | PASS | Emitted in chat |
| 4 | Tests | FAIL | `uv run pytest --cov=src`: 6 failed, 1040 passed, 1 warning |
| 5 | Lint | PASS | `ruff check .`: all checks passed |
| 6 | Format | PASS | `ruff format --check .`: 233 files already formatted |
| 7 | Types | PASS | `mypy .`: no issues in 229 source files |
| 8 | Coverage | PASS | TOTAL 99%; `core/svg.py` 100%, `services/storage_calls.py` 100%, `repositories/branding.py` 100%, `services/branding.py` 94% |
| 9 | OWASP | FAIL | Quadratic SVG sanitising lets one trainer upload occupy a worker (denial of service) |
| 10 | Code review | FAIL | Review done (`code-reviewer-findings.md`); its Major finding is open |

**Result:** FAIL (blocking: tests, open denial-of-service finding, uncommitted changes)

### Blocking Issues
- `src/core/svg.py:60-65`: `element.remove(child)` in a loop. `test__sanitise_svg__handles_many_disallowed_siblings_in_linear_time` took 4.67 s against a 2.0 s limit. Assign `element[:] = kept` once.
- `src/core/svg.py:68-76`: `image-set()`, `cross-fade()` and `src()` keep external references (3 cases of `test__sanitise_svg__strips_active_content`).
- `src/services/branding.py:131-137`: the public object is left behind after a write timeout or a database error (`test__branding__confirm_logo_write_timeout_removes_the_published_object`, `..._database_error_removes_the_published_object`).

### Open review findings without a failing test
- Quoted or fallback `url(#id)` forms are dropped silently.
- Deactivated trainer branding stays cached for up to 300 s.
- Unreadable cache entry raises instead of counting as a miss.
- `ObjectStorage` docstring and the API spec are behind the code.

---

## Verification Report: P4 Tasks 8-10 (branding), with SVG reference expansion and confirm re-read tests

**Tier:** Standard
**Date:** 2026-12-28
**Branch:** feature/epic-01-p4-part3 (uncommitted on `ddcf9e8`, worktree `.worktrees/epic-01-p4-part3`)

| # | Check | Status | Details |
|---|-------|--------|---------|
| 1 | Uncommitted changes | FAIL | 20 modified and 10 untracked files; `git diff --check` clean |
| 2 | File naming | PASS | `tasks/` and `specs/` files are skill-prefixed or README/MANIFEST |
| 3 | Context Summary present | PASS | Emitted in chat |
| 4 | Tests | FAIL | `uv run pytest --cov`: 14 failed, 1067 passed, 1 warning |
| 5 | Lint | PASS | `ruff check .`: all checks passed |
| 6 | Format | PASS | `ruff format --check .`: 233 files already formatted |
| 7 | Types | PASS | `mypy .`: no issues in 229 source files |
| 8 | Coverage | PASS | TOTAL 99%; `core/svg.py` 100%, `services/branding.py` 95%, `services/storage_calls.py` 100%, `core/images.py` 80% |
| 9 | OWASP | FAIL | Unbounded SVG reference expansion in a publicly served logo (stall in a viewer's browser not tested) |
| 10 | Code review | WARN | Fourth review done; its two Minor findings are the causes of the 14 failures and are open |

**Result:** FAIL (blocking: tests, uncommitted changes)

### Blocking Issues
- `src/core/svg.py:91-110` (8 tests): only `href` on `use` is restricted. `mask` and `clip-path` chains and cycles survive, and one level of `use` fan-out still describes 9 009 002 elements against a test limit of 1 000 000.
- `src/services/branding.py:138-143` and `_published_view` (6 tests): the re-read after a failed check is unguarded, so `SQLAlchemyError` or `OSError` replaces the 404, 422 or 502. Guard it as `_discard_unreferenced` does, then re-raise the original `DomainError`.

### Open items (non-blocking)
- Unchecked boxes under "Still open from the earlier reviews" in `code-reviewer-findings.md` (quoted `url()` forms, `ObjectStorage` docstring, API spec status codes).

---

## Verification Report: P4 Tasks 8-10, SVG test ceilings lowered to the real limits

**Tier:** Standard
**Date:** 2026-12-28
**Branch:** feature/epic-01-p4-part3 (uncommitted on `ddcf9e8`, worktree `.worktrees/epic-01-p4-part3`)

| # | Check | Status | Details |
|---|-------|--------|---------|
| 1 | Uncommitted changes | FAIL | 30 modified or untracked files; `git diff --check` clean |
| 2 | File naming | PASS | `tasks/` and `specs/` files are skill-prefixed or README/MANIFEST |
| 3 | Context Summary present | PASS | Emitted in chat |
| 4 | Tests | PASS | `uv run pytest --cov`: 1114 passed, 1 warning; `tests/unit/test_svg.py`: 74 passed |
| 5 | Lint | PASS | `ruff check .`: all checks passed |
| 6 | Format | PASS | `ruff format --check .`: 233 files already formatted |
| 7 | Types | PASS | `mypy .`: no issues in 229 source files |
| 8 | Coverage | PASS | TOTAL 99%; `core/svg.py` 100%, `services/branding.py` 95%, `api/v1/trainer/branding.py` 100%, `core/images.py` 80% |
| 9 | OWASP | PASS | Manual, not exhaustive: sanitiser, branding routes and service (tenant-scoped keys, size and type checks, DTD refused). `pip-audit` not run; `defusedxml` is a new dependency |
| 10 | Review against GOLDEN-PRINCIPLES | WARN | `services/branding.py` is 352 lines (guide: about 300) |

**Result:** FAIL (one unmet item: the work is uncommitted; all automated gates pass)

The test ceilings are 10 000 elements and 1 000 000 characters (`tests/unit/test_svg.py`), equal to the limits in `src/core/svg.py`.

### Open items (non-blocking)
- Eighth review Minor items: reused wide stroke cost, intended logo display size not stated, refusal reason not logged.
- Removed dash attributes are not documented in `specs/api-designer-spec.md`; quoted `url()` forms and nested `use` are dropped silently; `ObjectStorage` docstring and confirm status codes in the spec are out of date.

---

## Verification Report: P4 Tasks 8-10, `is_animated` unit tests

**Tier:** Standard
**Date:** 2026-12-28
**Branch:** feature/epic-01-p4-part3 (uncommitted on `ddcf9e8`, worktree `.worktrees/epic-01-p4-part3`)

| # | Check | Status | Details |
|---|-------|--------|---------|
| 1 | Uncommitted changes | FAIL | 31 modified or untracked files; `git diff --check` clean before this section was added |
| 2 | File naming | PASS | `tasks/` and `specs/` files are skill-prefixed or README/MANIFEST |
| 3 | Context Summary present | PASS | Emitted in chat |
| 4 | Tests | PASS | `uv run pytest --cov`: 1154 passed, 1 warning; `tests/unit/test_images.py`: 24 passed |
| 5 | Lint | PASS | `ruff check .`: all checks passed |
| 6 | Format | PASS | `ruff format --check .`: 234 files already formatted |
| 7 | Types | PASS | `mypy .`: no issues in 230 source files |
| 8 | Coverage | PASS | TOTAL 99%; `core/svg.py` 100%, `core/images.py` 93%, `services/branding.py` 95% |
| 9 | OWASP | PASS | Manual, not exhaustive: image checks, sanitiser, branding routes and service. `pip-audit` not run; `defusedxml` is a new dependency |
| 10 | Review against GOLDEN-PRINCIPLES | WARN | `services/branding.py` is 361 lines (guide: about 300) |

**Result:** FAIL (one unmet item: the work is uncommitted; all automated gates pass)

The test gap from the eleventh review is closed: in a scratch copy, removing the `VP8X` check failed 2 tests and removing the stop at `IDAT` failed 1. Its box in `code-reviewer-findings.md` is still unchecked. No `TODO`, `FIXME`, `HACK` or `xfail` in `src/` or `tests/`.

### Open items (non-blocking)
- Other Minor items under "Still open from the earlier reviews" in the eleventh review (refusal reason not logged, `specs/api-designer-spec.md` and `ObjectStorage` docstring behind the code, avatar pixel limit).

---

## Verification Report: P4 Tasks 11-12, camp submission seam, specs, README and OpenAPI error codes

**Tier:** Full (plan Task 12, Step 2)
**Date:** 2026-12-28
**Branch:** feature/epic-01-p4-part4 (uncommitted on `53f56d2`, worktree `.worktrees/epic-01-p4-part4`)

| # | Check | Status | Details |
|---|-------|--------|---------|
| 1 | Uncommitted changes | FAIL | 21 modified and 2 untracked files before this section (`tests/fakes/camps.py`, `tests/e2e/test_openapi_error_codes.py`); `git diff --check` clean |
| 2 | File naming | PASS | `tasks/TASK-001/` and `specs/` files are skill-prefixed (README/MANIFEST exempt) |
| 3 | Context Summary | PASS | Provided in chat |
| 4 | Tests | PASS | `uv run pytest --cov`: 1170 passed, 1 warning |
| 5 | Lint | PASS | `ruff check .`: all checks passed |
| 6 | Format | PASS | `ruff format --check .`: 236 files already formatted |
| 7 | Types | PASS | `mypy .`: no issues in 232 source files |
| 8 | Coverage | PASS | TOTAL 99%; `src/services/` 98.5%, `src/api/` 99.1% (plan target: at least 85%) |
| 9 | OWASP review | PASS | Manual review of the `src/` diff, not exhaustive: no new route or input; camp registration still refuses with `NOT_AVAILABLE`; no secret added |
| 10 | GOLDEN-PRINCIPLES review | WARN | `services/registration.py` is 398 lines and `services/factory.py` 320 (guide: about 300); both were over the guide before this change |
| 11 | CI checks | N/A | No `.github/workflows` in the repository |
| 12 | PR description | PENDING | No commit or PR for this branch yet |
| 13 | Specs updated | PASS | Both specs and the manifest are in the diff; content relies on the three reviews, not re-read here |
| 14 | TODO/FIXME/HACK | PASS | None in `src/` or `tests/` |
| 15 | User documentation | PASS | README covers the logo routes, unavailable purchase and camp services, and worker jobs |
| 16 | `pip-audit` (plan Task 12) | N/A | Not installed; not run, so dependencies are not audited |

**Result:** FAIL on the DoD Minimum only (uncommitted files). All automated gates that ran pass.

### Blocking Issues
- Commit the work, including the 2 untracked files (plan Task 12, Step 3). No code fix is needed.

### Open items (non-blocking)
- Third review Minor: approval and trainer branding routes do not declare `429 RATE_LIMITED`.
- Third review Minor: other routes still publish the default `422` schema and omit `PASSWORD_CHANGE_REQUIRED` (predates this change).
- Third review Minor on the test parameter name is closed by `is_readable`; its box in `code-reviewer-findings.md` is still unchecked.
- The stub gateway tests and the parameter rename were added after the third review and were not reviewed separately.

---

## Verification Report: Epic-01 audit gap fixes

**Tier:** Standard
**Date:** 2026-12-28
**Branch:** feature/epic-01-gaps (uncommitted on `69c1fde`)
**Scope:** the gap-fix change, including the 2 added purge-job integration tests.

| # | Check | Status | Details |
|---|-------|--------|---------|
| 1 | Uncommitted changes | WARN | Expected before commit: modified tracked files plus untracked `src/core/object_keys.py`, migration `0007`, `tests/integration/test_token_purge_races.py`, `tests/load/`, `writing-plans-plan-gaps.md` |
| 2 | File naming | PASS | `tasks/` and `specs/` files are skill-prefixed (README/MANIFEST exempt) |
| 3 | Context Summary | PASS | Provided in chat |
| 4 | Tests | PASS | `uv run pytest --cov`: 1260 passed, 1 warning |
| 5 | Lint | PASS | `ruff check .`: all checks passed |
| 6 | Format | PASS | `ruff format --check .`: 241 files already formatted |
| 7 | Types | PASS | `mypy .`: no issues in 237 source files |
| 8 | Coverage | PASS | 99% total; `jobs/identity_jobs.py` 99% (lines 406-407 missed), `refresh_tokens.py`, `one_time_tokens.py`, `erasure.py` and migration `0007` 100% |
| 9 | OWASP review | PASS | Relies on the five reviews in `code-reviewer-findings.md` (last: no findings) and a spot check of the auth, job and input validation diff. Not exhaustive; `pip-audit` not run. No tracked `.env` or `secrets/` files |
| 10 | GOLDEN-PRINCIPLES review | PASS | Covered by the same reviews; no TODO/FIXME/HACK in `src/` or `tests/` |

**Result:** PASS for commit (0 blocking issues)

### Open items (not DoD gates)
- NFR-001 and NFR-004 load targets are not met on the development host; product owner decision needed. The k6 scripts were not rerun here.
- DPO: ledger rows kept past `legal_retention_until` (G-1). Product/DPO: child-editable fields (GAP-D2), verification gate scope (GAP-D3).
- Commit, including the untracked files, before merge or PR.

---

## Verification Report: fixes for the OpenAPI error-code review findings

**Tier:** Standard
**Date:** 2026-12-28
**Branch:** feature/epic-01-remaining (`e9dfa5b` plus uncommitted changes)

| # | Check | Status | Details |
|---|-------|--------|---------|
| 1 | Uncommitted changes | FAIL | Modified: `specs/architect-architecture.md`, `src/api/v1/me/availability.py`, `src/api/v1/me/routes.py`, `tasks/TASK-001/code-reviewer-findings.md`, `tests/e2e/test_me_routes.py`, `tests/unit/test_openapi_schema.py`; this report modifies `verify-report.md` |
| 2 | File naming | PASS | `tasks/TASK-*` and `specs/` files are skill-prefixed (README/MANIFEST exempt) |
| 3 | Context Summary | PASS | Provided in chat |
| 4 | Tests | PASS | `uv run pytest -q --cov=src`: 1354 passed, 1 warning |
| 5 | Lint | PASS | `ruff check .`: all checks passed |
| 6 | Format | PASS | `ruff format --check .`: 245 files already formatted |
| 7 | mypy | PASS | `mypy .`: no issues in 241 source files |
| 8 | Coverage | PASS | 99% total; new e2e and schema tests cover the changed route metadata |
| 9 | OWASP review | PASS | Source diff changes only documented error codes; no runtime, input or auth change. Manual review |
| 10 | GOLDEN-PRINCIPLES review | PASS | No blocking deviations seen in the diff |

**Result:** FAIL on the DoD Minimum only (uncommitted files); all automated gates pass

### Blocking Issues
- Commit the changes (not requested in this run).

### Non-blocking, open
- The five findings of the 2026-12-28 review are addressed in the diff but still unchecked in `code-reviewer-findings.md`.
- Older unchecked findings in that file were not re-probed.

---

## Verification Report: partial-criteria fixes and the 7 refusal-path tests

**Tier:** Standard
**Date:** 2026-12-30
**Branch:** feature/epic-01-partials (`263f159` plus uncommitted changes; 0 commits behind `development`)
**Worktree:** `.worktrees/epic-01-partials`

| # | Check | Status | Details |
|---|-------|--------|---------|
| 1 | Uncommitted changes | FAIL | 30 files: 25 modified and 4 untracked before this report, plus this report |
| 2 | File naming | PASS | `tasks/` and `specs/` files are skill-prefixed (README/MANIFEST exempt) |
| 3 | Context Summary | PASS | Provided in chat |
| 4 | Tests | PASS | `uv run --frozen pytest -q --cov=src`: 1478 passed, 1 warning (test JWT key length), 283 s |
| 5 | Lint | PASS | `ruff check .`: all checks passed |
| 6 | Format | PASS | `ruff format --check .`: 270 files already formatted |
| 7 | mypy | PASS | `mypy .`: no issues in 266 source files |
| 8 | Coverage | PASS | 99% total; `rsvps.py` 99% (line 158 missed), `payment_methods` and `events` services 100% |
| 9 | OWASP review | PASS | Manual review of the uncommitted `src/` diff: ownership checks, row locks, impersonation block, production guard on local commerce, exception type only in logs. Committed part relies on earlier reviews. No tracked `.env` or `secrets/`; `pip-audit` not run |
| 10 | GOLDEN-PRINCIPLES review | WARN | `RsvpService.request` and `_book` exceed the ~30-line guideline; not blocking |

**Result:** FAIL on the DoD Minimum only (uncommitted files); all automated gates pass

### Blocking Issues
- Commit the changes, including the 4 untracked files (not requested in this run).

### Non-blocking, open
- The last entry in `code-reviewer-findings.md` records 1471 tests; the 7 newer tests have no recorded review.
- `rsvps.py` line 158 (child profile gone during the recheck) has no test.
- Midnight availability conflicts need a product decision; provider-token retention needs a DPO decision.
- `url_for` can block the event loop while role credentials refresh.
- A database that ran the earlier version of migration 0009 must be recreated or downgraded first.
- `git diff --check` clean; no TODO/FIXME/HACK in `src/` or `tests/`.

---

## Verification Report: final Epic-01 criteria (deadlock fix and minor findings)

**Tier:** Standard
**Date:** 2026-12-30
**Branch:** feature/epic-01-final
**Scope:** commits `943e84e..HEAD` plus the 9 uncommitted files.

| # | Check | Status | Details |
|---|-------|--------|---------|
| 1 | Uncommitted changes | WARN | 9 modified task files before this report (which is one of the changes after writing: 10). Commit pending |
| 2 | File naming | PASS | All files in `tasks/TASK-*/` and `specs/` are skill-prefixed, or README/MANIFEST |
| 3 | Context Summary present | PASS | Emitted in chat |
| 4 | Tests | PASS | `uv run pytest --cov=src`: 1497 passed, 1 warning |
| 5 | Lint | PASS | `uv run ruff check .`: all checks passed |
| 6 | Format | PASS | `uv run ruff format --check .`: 278 files already formatted |
| 7 | Types | PASS | `uv run mypy .`: no issues in 274 source files |
| 8 | Coverage | PASS | TOTAL 99% (75 of 6563 lines missed) |
| 9 | OWASP (manual, `src` diff) | PASS | Content read is role- and tenant-scoped; user status read from DB on each request; new SQL is parameterised; migration validates the role identifier. See note 1 |
| 10 | GOLDEN-PRINCIPLES (manual) | PASS | No violation seen in the `src` diff; line length follows the project's ruff config (100) |

**Result:** PASS on code gates (0 code failures). The Minimum item "no uncommitted task changes" is met only after the commit.

Notes (non-blocking):
1. Expired impersonation tokens are now audited whatever their age (01.07#5, `src/api/impersonation.py`). The holder of an old, validly signed token can keep adding rows to the append-only audit log.
2. Full-tier items not run: no CI configuration in the repo, branch has no upstream, `gh` is not installed. `grep` for TODO/FIXME/HACK in `src` and `tests` found none.

---

## Verification Report: dependent-delete retry and owner-lock tests

**Tier:** Standard
**Date:** 2026-12-30
**Branch:** feature/epic-01-final (`c9e616a` plus uncommitted changes)
**Scope:** 3 new tests in `tests/integration/test_player_service.py`; gates run on the whole project.

| # | Check | Status | Details |
|---|-------|--------|---------|
| 1 | Uncommitted changes | FAIL | `tests/integration/test_player_service.py`, `tasks/TASK-001/code-reviewer-findings.md`, and now this report |
| 2 | File naming | PASS | All files in `tasks/TASK-*/` and `specs/` are skill-prefixed, or README/MANIFEST |
| 3 | Context Summary present | PASS | Emitted in chat |
| 4 | Tests | PASS | `uv run pytest --cov=src`: 1500 passed, 1 warning, 250 s; the 3 new tests also pass alone |
| 5 | Lint | PASS | `uv run ruff check .`: all checks passed |
| 6 | Format | PASS | `uv run ruff format --check .`: 278 files already formatted |
| 7 | Types | PASS | `uv run mypy .`: no issues in 274 source files |
| 8 | Coverage | PASS | TOTAL 99% (74 of 6563 lines missed); `services/players.py` 99% (line 118 missed) |
| 9 | OWASP (manual) | PASS | The uncommitted code change is test-only. Committed `src/` was not re-reviewed in this run |
| 10 | GOLDEN-PRINCIPLES (manual) | PASS | Uncommitted test diff only |

**Result:** FAIL on the DoD Minimum only (uncommitted files); all code gates pass

### Blocking Issues
- Commit the changes (not requested in this run).

### Not run
- Full-tier CI and PR items, k6, `pip-audit`. `git diff --check` is clean; no TODO/FIXME/HACK in `src/` or `tests/`.
- The 3 new tests have no recorded code review.

---

## Verification Report: last three Epic-01 criteria (01.04#1, 01.06#4, 01.07#6)

**Tier:** Standard
**Date:** 2026-12-30
**Branch:** feature/epic-01-last3 (uncommitted on `62f343e`)
**Scope:** the whole uncommitted change; gates run on the whole project.

| # | Check | Status | Details |
|---|-------|--------|---------|
| 1 | Uncommitted changes | FAIL | 22 modified files and the untracked `writing-plans-plan-epic01-last3.md` before this report; this report makes 23 modified |
| 2 | File naming | PASS | All files in `tasks/TASK-*/` and `specs/` are skill-prefixed, or README/MANIFEST |
| 3 | Context Summary present | PASS | Emitted in chat |
| 4 | Tests | PASS | `uv run pytest --cov=src --cov-branch`: 1511 passed, 1 warning, 229 s |
| 5 | Lint | PASS | `uv run ruff check .`: all checks passed |
| 6 | Format | PASS | `uv run ruff format --check .`: 278 files already formatted |
| 7 | Types | PASS | `uv run mypy .`: no issues in 274 source files |
| 8 | Coverage | PASS | TOTAL 98% with branches; no missed line falls in the changed code of `players.py` or `registration.py` |
| 9 | OWASP (manual, `src` diff) | PASS | Parent link still required to create or restore a link; header value comes from a verified token; new query is parameterised; job payload holds UUIDs only |
| 10 | Code review (manual) | WARN | Last recorded review ran at 1505 tests; the 6 tests added since have no recorded review. This run read the test diff but is not a full review |

**Result:** FAIL on the DoD Minimum only (uncommitted files); all code gates pass

### Blocking Issues
- Commit the changes.

### Open
- Product owner to confirm the one-hour merge window (architect L-2).
- The sender contract (`EmailDeliveryError` without the address) is documented, not enforced.

### Not run
- Full-tier CI and PR items (no CI configuration in the repo), k6, `pip-audit`. `git diff --check` is clean; no TODO/FIXME/HACK in `src/` or `tests/`.

---

## Verification Report: deactivated trainer hiding (01.12#3)

**Tier:** Standard
**Date:** 2026-12-31
**Branch:** feature/epic-01-012-3 (worktree `.worktrees/epic-01-012-3`, uncommitted on `61379ae`)
**Scope:** the whole uncommitted change; gates run on the whole project.

| # | Check | Status | Details |
|---|-------|--------|---------|
| 1 | Uncommitted changes | FAIL | 12 modified files and the untracked `writing-plans-plan-epic01-012-3.md` before this report; this report makes 13 modified |
| 2 | File naming | PASS | All files in `tasks/TASK-*/` and `specs/` are skill-prefixed, or README/MANIFEST |
| 3 | Context Summary present | PASS | Emitted in chat |
| 4 | Tests | PASS | `uv run pytest -q --cov=src --cov-branch`: 1518 passed, 1 warning, 238 s |
| 5 | Lint | PASS | `uv run ruff check .`: all checks passed |
| 6 | Format | PASS | `uv run ruff format --check .`: 278 files already formatted |
| 7 | Types | PASS | `uv run mypy .`: no issues in 274 source files |
| 8 | Coverage | PASS | TOTAL 98% with branches; no missed line or branch falls in the changed code of `identity_jobs.py`, `approvals.py`, `admin.py` or `factory.py` |
| 9 | OWASP (manual, `src` diff) | PASS | List stays scoped to the parent; queries are parameterised; hiding a row is not used as authorization; the cache key uses the stored slug |
| 10 | Code review | PASS | Last recorded review ran at 1518 tests: no findings |

**Result:** FAIL on the DoD Minimum only (uncommitted files); all code gates pass

### Blocking Issues
- Commit the changes: Task 3 of `writing-plans-plan-epic01-012-3.md`.

### Open
- Product owner to confirm that a request with an unconfirmed charge stays visible for a deactivated trainer (H-1).

### Not run
- Full-tier CI and PR items (no CI configuration in the repo), k6, `pip-audit`. `git diff --check` is clean; no TODO/FIXME/HACK in `src/` or `tests/`.

---

## Verification Report: impersonation audit gaps (01.07#5, 01.07#6)

**Tier:** Standard
**Date:** 2026-12-31
**Branch:** feature/epic-01-07-audit (worktree `.worktrees/epic-01-07-audit`, uncommitted on `38a1e63`)
**Scope:** the whole uncommitted change; gates run on the whole project.

| # | Check | Status | Details |
|---|-------|--------|---------|
| 1 | Uncommitted changes | FAIL | 12 modified files and the untracked `writing-plans-plan-epic01-07-audit.md` before this report; this report makes 13 modified |
| 2 | File naming | PASS | All files in `tasks/TASK-*/` and `specs/` are skill-prefixed, or README/MANIFEST |
| 3 | Context Summary present | PASS | Emitted in chat |
| 4 | Tests | PASS | `uv run pytest -q --cov=src`: 1534 passed, 1 warning (`InsecureKeyLengthWarning` in a codec test), 232 s |
| 5 | Lint | PASS | `uv run ruff check .`: all checks passed |
| 6 | Format | PASS | `uv run ruff format --check .`: 278 files already formatted |
| 7 | Types | PASS | `uv run mypy src tests` and `uv run mypy .`: no issues in 274 source files |
| 8 | Coverage | PASS | TOTAL 99% (lines); `impersonation.py`, `routes.py`, `audit.py`, `sessions.py` 100%; `auth.py` 98%, `deps.py` 99%, the new audit branch is covered |
| 9 | OWASP (manual, `src` diff) | PASS | Middleware and `HTTPBearer` share one header parser; audit metadata holds method and path only (no query string); the refresh audit row is in the rotation transaction |
| 10 | Golden principles / review | PASS | Self-reviewed the diff. The last code review ran at 1527 tests, so the 7 test cases added since have had self-review only |

**Result:** FAIL on the DoD Minimum only (uncommitted files); all code gates pass

### Blocking Issues
- Commit the changes (plan file and `code-reviewer-findings.md` included; the plan's `git add` commands omit the findings file).

### Open
- Product owner to confirm that a refused refresh of an impersonation session writes no `impersonation.request` row, while BR-010 says every request is audited.

### Not run
- Full-tier CI and PR items (no CI configuration found), k6, `pip-audit`. `git diff --check` is clean; no TODO/FIXME/HACK in `src/` or `tests/`.

---

## Verification Report: hidden routes keep 401 IMPERSONATION_EXPIRED (01.07#4)

**Tier:** Standard
**Date:** 2026-12-31
**Branch:** feature/epic-01-last-gaps (worktree `.worktrees/epic-01-last-gaps`, uncommitted on `22c57df`)
**Scope:** `src/api/hidden.py`, `src/api/openapi.py`, `tests/e2e/test_availability_routes.py`; gates run on the whole project.

| # | Check | Status | Details |
|---|-------|--------|---------|
| 1 | Uncommitted changes | PENDING | Expected (pre-commit): 3 modified files, untracked plan file, and now this report |
| 2 | File naming | PASS | Files in `tasks/TASK-001/` and `specs/` are skill-prefixed, or README/MANIFEST |
| 3 | Context Summary present | PASS | Emitted in chat |
| 4 | Tests | PASS | `uv run pytest -q --cov`: 1538 passed, 1 warning, 225 s |
| 5 | Lint | PASS | `uv run ruff check .`: all checks passed |
| 6 | Format | PASS | `uv run ruff format --check .`: 278 files already formatted |
| 7 | Types | PASS | `uv run mypy .`: no issues in 274 source files |
| 8 | Coverage | PASS | TOTAL 99%; the new e2e test (4 cases) covers both hidden routes, exited and expired sessions |
| 9 | OWASP (manual, diff) | PASS | Only the two impersonation codes pass through; other 401/403 stay 404. A holder of an ended impersonation token now gets 401 on these routes, which shows they exist (intended by plan D1) |
| 10 | GOLDEN-PRINCIPLES (manual) | PASS | No deviation seen in the diff |

**Result:** PASS for commit (0 blocking issues)

### Non-blocking
- `specs/api-designer-spec.md` line 1013 still says a bad or expired token gets 404 and names only the 403 exception. Add `401 IMPERSONATION_EXPIRED` (it already follows from line 73).

### Not run
- Full-tier CI and PR items, `pip-audit`. `git diff --check` is clean; no TODO/FIXME/HACK in the changed files.

---

## Verification Report: coach invites match by CITEXT, not casefold() (01.08#2)

**Tier:** Standard
**Date:** 2026-12-31
**Branch:** feature/epic-01-last-gaps (worktree `.worktrees/epic-01-last-gaps`, uncommitted)
**Scope:** `src/repositories/share_links.py`, `src/services/registration.py`, `tests/integration/test_registration_service.py`; gates run on the whole project.

| # | Check | Status | Details |
|---|-------|--------|---------|
| 1 | Uncommitted changes | PENDING | Expected (pre-commit): 3 modified source/test files, this report, untracked plan file |
| 2 | File naming | PASS | `tasks/TASK-001/` files are skill-prefixed; `specs/` adds only README/MANIFEST as unprefixed |
| 3 | Context Summary present | PASS | Emitted in chat |
| 4 | Tests | PASS | `uv run pytest -q --cov=src`: 1540 passed, 1 warning, 223 s |
| 5 | Lint | PASS | `uv run ruff check .`: all checks passed |
| 6 | Format | PASS | `uv run ruff format --check .`: 278 files already formatted |
| 7 | Types | PASS | `uv run mypy .`: no issues in 274 source files |
| 8 | Coverage | PASS | 99% total; `is_addressed_to` and `_require_target` lines are not in the missed lists |
| 9 | OWASP | PASS | Parameterized query; invite check is still before the account lookup on register. Manual review of the diff |
| 10 | Self-review (GOLDEN-PRINCIPLES) | PASS | Layering kept: query in the repository, error in the service |

**Result:** PASS (0 blocking issues)

### Notes
- A temporary integration test (removed afterwards) confirmed on PostgreSQL that `is_addressed_to` ignores letter case and rejects another address. The committed tests have no case-only variant; adding one is optional.
- The new test was not re-run against the old code in this verification.

---

## Verification Report: record replaced email addresses (01.13#7, write side)

**Tier:** Standard
**Date:** 2026-12-31
**Branch:** feature/epic-01-last-gaps (worktree `.worktrees/epic-01-last-gaps`, uncommitted)
**Scope:** `user_email_history` model, migration 0011, users repository, email_change service, 2 test files; gates run on the whole project.

| # | Check | Status | Details |
|---|-------|--------|---------|
| 1 | Uncommitted changes | PENDING | Expected (pre-commit): 5 modified source/test files, untracked migration and plan file, this report |
| 2 | File naming | PASS | `tasks/TASK-001/` files are skill-prefixed |
| 3 | Context Summary present | PASS | Emitted in chat |
| 4 | Tests | PASS | `uv run pytest -q --cov=src`: 1541 passed, 1 warning, 234 s |
| 5 | Lint | PASS | `uv run ruff check .`: all checks passed |
| 6 | Format | FAIL | `uv run ruff format --check .`: `tests/e2e/test_email_change.py` (line 40) would be reformatted |
| 7 | Types | PASS | `uv run mypy .`: no issues in 275 source files |
| 8 | Coverage | PASS | 99% total; model and users repository 100%; the new e2e test asserts the recorded row |
| 9 | OWASP (manual, diff) | PASS | ORM insert, no new input surface; row is added in the confirm unit of work |
| 10 | Self-review (GOLDEN-PRINCIPLES) | PASS | Query in the repository, call in the service |

**Result:** FAIL (1 blocking issue)

### Blocking Issues
- Format: run `uv run ruff format tests/e2e/test_email_change.py`, then re-check.

### Notes
- Erasure does not yet delete `user_email_history` rows, so replaced addresses survive erasure until that later task lands.

---

## Verification Report: pre-commit 01.13#7 erasure, final gate for the branch

**Tier:** Standard
**Date:** 2026-12-31
**Branch:** feature/epic-01-last-gaps (worktree `.worktrees/epic-01-last-gaps`): 3 commits over `origin/development` plus the uncommitted erasure change
**Scope:** `src/repositories/erasure.py`, `src/services/erasure.py`, 2 test files, `specs/`; gates run on the whole project.

| # | Check | Status | Details |
|---|-------|--------|---------|
| 1 | Uncommitted changes | PENDING | Expected (pre-commit): 7 modified files, untracked plan file and `tests/unit/test_erasure_redaction.py` |
| 2 | File naming | PASS | `tasks/TASK-001/` files are skill-prefixed; `specs/` adds only README/MANIFEST as unprefixed |
| 3 | Context Summary present | PASS | Emitted in chat |
| 4 | Tests | PASS | `uv run pytest --cov -q`: 1550 passed, 1 warning, 233 s |
| 5 | Lint | PASS | `uv run ruff check .`: all checks passed |
| 6 | Format | PASS | `uv run ruff format --check .`: 280 files already formatted (the earlier format failure is fixed) |
| 7 | Types | PASS | `uv run mypy .`: no issues in 276 source files |
| 8 | Coverage | PASS | 99% total; `services/erasure.py` 100%, `repositories/erasure.py` 99% (line 223, the unreachable NULL guard) |
| 9 | OWASP (manual, diff) | PASS | Parameterized queries, `autoescape` on LIKE, `re.escape` on the pattern; blanket app-role grants include UPDATE on the reason tables |
| 10 | GOLDEN-PRINCIPLES (manual) | PASS | Queries in the repository, orchestration in the service |

**Result:** PASS (0 blocking issues)

### Non-blocking
- `specs/api-designer-spec.md` line 756 still says an expired or closed impersonation gets 404 on hidden routes. The branch returns `401 IMPERSONATION_EXPIRED` (line 1013, admin availability, is already correct). Fix before the PR (Full tier: specs updated).
- The limits in the plan (addresses replaced before migration 0011, free text, concurrent email change) and informing the DPO about `user_email_history` belong in the PR description.

### Not run
- Full-tier CI and PR items, `pip-audit`. `git diff --check` is clean; no TODO/FIXME/HACK in added lines.

---

## Verification Report: erasure review fixes (US-01.13), shared-address invite test

**Tier:** Standard
**Date:** 2026-12-31
**Branch:** feature/epic-01-last-gaps (uncommitted on `d5f2325`, worktree `epic-01-last-gaps`)

| # | Check | Status | Details |
|---|-------|--------|---------|
| 1 | Uncommitted changes | WARN | 13 modified files before this append (this report makes 14) and untracked `tests/integration/test_erasure_reason_races.py`; all must be committed |
| 2 | File naming | PASS | `tasks/` and `specs/` files are skill-prefixed (README/MANIFEST exempt) |
| 3 | Context Summary | PASS | Provided in chat |
| 4 | Tests | PASS | `uv run pytest --cov`: 1560 passed, 1 warning (226 s) |
| 5 | Lint | PASS | `ruff check .`: all checks passed; `git diff --check` clean |
| 6 | Format | PASS | `ruff format --check .`: 281 files already formatted |
| 7 | mypy | PASS | `mypy .`: no issues in 277 source files |
| 8 | Coverage | PASS | 99% total; `services/erasure.py` 100%, `repositories/erasure.py` 99% |
| 9 | OWASP review | PASS | Manual, diff only: queries are parameterised, the redaction pattern escapes the address, no route or auth guard added, no tracked `.env` or `secrets/` |
| 10 | GOLDEN-PRINCIPLES review | PASS | Relies on the recorded code review (no open findings) and a read of the diff |

**Result:** PASS for commit (0 blocking issues)

Not run: k6, `pip-audit` (not part of the Standard tier). Full-tier checks not run.

### Open items
- DPO: confirm retention of `user_email_history`; state it in the PR description.
