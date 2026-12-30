# ADR-0002: Access tokens are not revoked with their refresh family (accepted gap)

## Status
Proposed. The architect spec records this as an accepted gap for MVP. The code reviewer flagged it as an open
finding (`tasks/TASK-001/code-reviewer-findings.md`). It needs explicit owner sign-off, or the fix in
"Alternatives" must be scheduled.

## Context
Access tokens are stateless JWTs (15 min, `access_ttl_seconds`), with claims `sub, role, trainer_id, fid, act?, jti`.
`fid` is the refresh family id (A1, needed by `POST /me/password`).

Revocation events that revoke the refresh family: logout, password change or reset, refresh reuse detection, account
erasure, and deactivation.

`get_principal` (`src/api/deps.py`) verifies the signature and expiry, then reads user status from the
database (01.12#1) and role and tenant link through the 30 s Redis principal cache. It does not check whether `fid` is revoked. The `Principal` carries
`family_id` but nothing reads it for revocation.

As a result, after any of the events above, an already-issued access token keeps working until it expires.

## Decision
Accept the gap for MVP. Bound it to the access TTL (15 min) and keep the other state checks per request:

- Status is read from the database per request. Role and tenant-link changes are re-read with the 30 s cache bound.
- Refresh tokens are revoked immediately, so no new access token can be minted from the family.
- The README documents the gap for operators.

## Consequences

### Positive
- One primary-key status lookup per authenticated request beyond the principal cache.
- No new revocation state to keep in sync with the refresh table.

### Negative
- Logout and password change do not end an active session for up to 15 min. This matters for a stolen access token
  and for the "revoke every other family" guarantee of `POST /me/password`.
- Refresh reuse detection revokes the family, but a stolen access token from that family stays valid until expiry.
- Deactivation and erasure cut access on the next request through the status read; the family revocation itself
  does not cut access tokens.

- A tenant switch (`POST /auth/switch-context`) rotates the refresh token but does not invalidate the access token
  issued before it. The previous access token keeps its old `trainer_id` claim until expiry (15 min), and stays valid
  for that tenant while the link exists, because `get_principal` re-checks the link per request. Intentional under
  stateless access tokens. A client must discard the old access token after a switch. If the link is removed, the
  30 s principal cache bound applies. The switch is audited as `auth.context_switched` (`from`, `to`).

### Neutral
- The bound is a configuration value (`access_ttl_seconds`). Reducing it shrinks the window at the cost of more refreshes.

## Alternatives

1. **Redis revoked-family set.** Write `revoked:family:{fid}` with TTL = access TTL on every family revocation, and
   check it in `get_principal`. Closes the gap within one request. Cost: one Redis read per request, and a new failure
   mode (Redis unavailable must fail closed). Recommended if the owner does not accept the 15 min window.
2. **Shorter access TTL** (for example 5 min). Narrows the window without new state. Cost: more refresh traffic.
3. **Session table check on every request.** Strongest, but adds a DB read to every request. Not justified for MVP.

## References
- `specs/architect-architecture.md`, section 1 (accepted gap, access-token revocation)
- `specs/api-designer-spec.md`, authentication header and `POST /me/password`
- `tasks/TASK-001/code-reviewer-findings.md`, finding "Access tokens survive family revocation until expiry"
- `README.md`, known gap note
