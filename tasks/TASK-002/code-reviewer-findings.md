# Code Review: TASK-002 (trainer link-end, CommitmentGuard, error codes, R-01 test, occupancy query)

Reviewed: uncommitted changes in worktree `.worktrees/task-002-trainer-link-end` against `HEAD` (4f33d81).
Date: 2026-12-15

## Summary

The change is small, well layered and matches the plan and `specs/api-designer-spec.md` "[TASK-002] DELETE /trainer/players/{player_id}". The RSVP call runs with no transaction open, the locked re-read handles the lost-race case, cache invalidation happens after commit, and the occupancy query returns counts only. No critical issues. Two major issues: the OpenAPI/spec contract omits two reachable error codes, and the impersonation audit path (`act`), which is the reason R-01/R-04 allow super_admin use of this route, has no test. The rest are minor.

Counts: Critical 0, Major 2, Minor 8.

## Issues Found

### Critical (Must Fix)

None.

### Major (Should Fix)

- [ ] **Documented contract misses reachable error codes.** `src/api/v1/trainer/routes.py:29-35`. The route depends on `require_tenant_scope` (raises `404 CONTEXT_NOT_LINKED` when the token has no tenant or `context_valid=False`) and on `get_gated_principal` (raises `403 PASSWORD_CHANGE_REQUIRED`). Neither code is in `error_responses(...)`, and the spec status-code line (`specs/api-designer-spec.md`, TASK-002 section) lists only `404 NOT_FOUND`. A client that branches on `error_code` for the 404 case gets a code it was not told about. The `PATCH /me` route lists `PASSWORD_CHANGE_REQUIRED`, so this route breaks the existing convention.
  **Fix:** add `ErrorCode.CONTEXT_NOT_LINKED` and `ErrorCode.PASSWORD_CHANGE_REQUIRED` to `error_responses(...)` and to the spec status-code line. Add one e2e test for a trainer token with `context_valid=False`, or a stale tenant, returning `404 CONTEXT_NOT_LINKED`.

- [ ] **Impersonation audit (`act_user_id`) is not tested.** `src/services/trainer_players.py:61-64`, `src/api/v1/trainer/routes.py:46`. The spec says "`act` is recorded when impersonated", and R-01/R-04 make an impersonated trainer token the only way a super_admin can call this route. Every test calls `end_link` with `act_user_id=None`, so a regression that drops `act_user_id=principal.act` in the route would pass the whole suite.
  **Fix:** add a service test that passes `act_user_id=<admin uuid>` and asserts `AuditLog.act_user_id`. Add a route test that overrides `get_gated_principal` with `act=<admin uuid>` and asserts the audit row. Add a route test showing that a direct super_admin token gets `403 FORBIDDEN` on this route. The generic `/probe` test covers `require_role` but not the route wiring.

### Minor (Consider)

- [ ] **Inconsistent `CommitmentGuard` wiring.** `src/services/players.py:74` builds `CommitmentGuard(rsvp)` inside the constructor, while `ServiceBuilder.trainer_players()` (`src/services/factory.py:102`) injects it. Two construction paths for one rule make it harder to swap or spy on the guard in tests, and `PlayerService` still takes `rsvp` only to wrap it.
  **Fix:** inject `commitments: CommitmentGuard` into `PlayerService` from `ServiceBuilder.players()` and drop the `rsvp` parameter.

- [ ] **Actor id is taken from the tenant scope, not the principal.** `src/api/v1/trainer/routes.py:44`, `src/services/trainer_players.py:63`. `actor_user_id=trainer_id` assumes `principal.user_id == scope.trainer_id` for the TRAINER role. This holds today, but it ties the audit actor to a tenant id. If a future role (for example a trainer admin) is allowed on this route, the audit will name the wrong actor.
  **Fix:** pass `actor_user_id=principal.user_id` separately from `trainer_id`.

- [ ] **Unreachable `NOT_FOUND` branch.** `src/services/trainer_players.py:57-59`. The link row was found under `FOR UPDATE` and `player_profile_id` is an FK, so `get_profile` cannot return `None`. Raising `NOT_FOUND` at that point, after a link was found, would also contradict step 1 of the spec.
  **Fix:** keep it only as a typed narrowing guard (`assert profile is not None` or an internal error), or load the profile with the link in one join.

- [ ] **Idempotent retry skips cache invalidation.** `src/services/trainer_players.py:48-49`. If Redis fails after commit, the client gets 5xx and retries. The retry returns early at `INACTIVE` without invalidating, so stale principals live until the 30 s TTL. The spec accepts this bound, so this is acceptable. Add a one-line comment so nobody "fixes" the early return later.

- [ ] **No test for the lost-race branch.** `src/services/trainer_players.py:54-55`. The path where the link turned inactive between the RSVP check and the lock is not covered.
  **Fix:** make the `FakeRsvpGateway` side effect deactivate the link (through a separate session) during the check, then assert 204/no audit row.

- [ ] **Presentation concern in the repository layer.** `src/repositories/tenancy.py:39-45`. `TrainerOccupancy.as_error_details()` formats the error envelope `details`. This belongs to the service that raises `TENANT_NOT_EMPTY` (P3 `AdminService.erase`). `trainer_occupancy`, `redeemable_share_link_clause`, `TENANT_NOT_EMPTY` and `TARGET_NOT_ACTIVE` also have no production caller yet. The plan registers this as deferred, so it is accepted, but it is dead code until P3 lands.
  **Fix:** move `as_error_details` to the erase service when P3 lands. Make sure redemption reuses `redeemable_share_link_clause`, as its docstring requires.

- [ ] **Cache test can pass without testing anything.** `tests/integration/test_trainer_players_service.py:161-174`. The test asserts `get(...) is None` after `end_link` but never checks that `set(...)` populated the cache first. If `set` refuses the write (generation mismatch), the test still passes. Also, `generations = {}` is untyped and the fixture name `service_deps_cache` does not describe what it is.
  **Fix:** assert `await cache.get(user.id, trainer.id) == state` before the call, type the dict as `dict[UUID, int]`, and rename the fixture to `principal_cache`.

- [ ] **Spec drift on `ACTIVE_COMMITMENTS` details.** `src/services/commitments.py:31`. The spec error table says `details` = count only. `RsvpGateway.has_future_paid_commitments` returns a bool, so no count exists and the error carries no `details`. The behaviour is inherited from the TASK-001 parent path.
  **Fix:** either change the spec table to "no details", or extend the port to return a count (an Epic-02 contract change).

### Positive Notes

- The RSVP call runs with no open transaction, and the second phase re-reads under `FOR UPDATE` with `populate_existing`. The lost race returns the requested end state instead of an error.
- Cache invalidation runs after commit, for both the owner and the child login.
- A foreign-tenant link is indistinguishable from a missing one (404), so the route does not reveal which profiles exist in other tenants (FR-012).
- `trainer_occupancy` returns three counts in one round trip with `now` taken from the `Clock`, not SQL `now()`. `as_error_details` exposes counts only, with no ids, which fits GDPR.
- `redeemable_share_link_clause` is a single predicate meant to be reused by redemption and erasure, so the two cannot drift apart.
- Extracting `CommitmentGuard` removes duplication. The timeout test was retargeted to the new module, not deleted.
- The R-01 regression test uses a minimal FastAPI app with a dependency override, as the project testing rules require.
- Tests cover the trainer's own link versus another trainer's link, foreign and unknown profiles, idempotency with no RSVP call, the 409 with no state change, and 401/403.

## Verification Evidence (DOD Standard tier)

| Check | Command | Result |
|-------|---------|--------|
| Lint | `uv run ruff check src tests` | All checks passed |
| Format | `uv run ruff format --check src tests` | 125 files already formatted |
| Types | `uv run mypy src tests` | Success: no issues found in 125 source files |
| Tests | `uv run pytest -q` | 251 passed, 1 warning (pre-existing `InsecureKeyLengthWarning` in the JWT codec test) |
| File naming | new files in `src/`, `tests/`, this report | follows the conventions |

Process notes:
- All TASK-002 code is still uncommitted in the worktree. The plan expected one commit per task.
- The TASK-002 task docs and the spec/architecture edits (`specs/*.md`, `tasks/TASK-002/`, `tasks/.task-counter`) are uncommitted in the main checkout on `development`, not in the feature worktree. Make sure they land in the same PR as the code.
