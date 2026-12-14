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
