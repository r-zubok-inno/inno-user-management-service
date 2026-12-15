# Epic-01 P3/P4 Residual Decisions Design

## Problem Statement

P3 (admin) and P4 (child and branding) already have architecture (`specs/architect-architecture.md`) and
endpoint contracts (`specs/api-designer-spec.md`) from TASK-001. Only edge cases the source spec leaves
undefined remain. This note fixes them so `/writing-plans` does not have to ask.

## Proposed Solution

Keep the TASK-001 design unchanged. Apply the decisions below as deltas.

| # | Decision | Closes |
|:---|:---|:---|
| R-01 | super_admin cannot create dependent profiles or approve/deny purchases directly (`403`). Admin acts as a parent only through impersonation. Permission matrix cells become ❌ with a 403 test each. | N-06 |
| R-02 | Erasing a trainer who still has active `trainer_player_links`, active coaches or active share links returns `409 TENANT_NOT_EMPTY`. The admin deactivates the trainer first and resolves players and coaches. Parent erasure still cascades to dependents. | new |
| R-03 | Approval expiry is enforced by time, not only by status. `approve`/`deny` lock the row, and when `expires_at <= now` they set `expired` in the same transaction and return `409 APPROVAL_NOT_PENDING`. `GET /me/approvals` excludes `pending` rows past `expires_at`. `expire_purchase_approvals` is a sweeper only. | new |
| R-04 | Impersonation target must be `status=active` and not `super_admin`. Otherwise `409 TARGET_NOT_ACTIVE` (new error code). The impersonated token keeps the per-request status check. | new |
| R-05 | Latency: `GET /me` p95 < 100 ms (binding), other profile GETs < 200 ms. | N-04 |
| R-06 | Q-01.05 assumption kept; all 7 emails required at launch. | Q-01.04/05 |

## Architecture

No change. Touch points:

- `services/admin.py` (P3): erasure adds a tenant-emptiness check for trainer targets before anonymising.
- `services/approvals.py` (P4): shared `_assert_pending_and_not_expired` helper used by approve and deny; the
  lazy flip to `expired` writes the audit row.
- `services/impersonation.py` (P3): status check next to the existing super_admin check.
- Permission matrix tests: one `403` test for admin on dependent creation and on approve/deny.

## Data Model

No new tables or columns. `ErrorCode` gains `TENANT_NOT_EMPTY` (409) and `TARGET_NOT_ACTIVE` (409).

## API Design

Deltas to `specs/api-designer-spec.md`:

- `DELETE /admin/users/{user_id}`: add `409 TENANT_NOT_EMPTY` (trainer targets only; `details` lists counts of active links, coaches, share links, never player identities).
- `POST /admin/users/{user_id}/impersonate`: add `409 TARGET_NOT_ACTIVE`.
- `POST /me/approvals/{id}/approve|deny`: `409 APPROVAL_NOT_PENDING` also covers the lazily expired case.
- `GET /me/approvals`: expired-by-time rows are excluded from the default `status=pending` view.

## Error Handling

- Lazy expiry flips the row even though the request returns `409`; the flip is committed (not rolled back with the error).
- `TENANT_NOT_EMPTY` is checked under the same transaction that would anonymise, to avoid a link being created between check and erase.

## Testing Strategy

- Unit: expiry boundary (`expires_at == now`, one second before and after) with the `Clock` fake.
- E2E: admin gets `403` on dependent create and approve/deny; trainer erase with and without active links; impersonating pending, inactive, deleted and active targets.
- Concurrency: erase racing a new share-link redemption on the same trainer.
- Regression: the 10-way parallel approve still yields one effect.

## Security Considerations

- Removing the direct admin path for approvals keeps every admin action on behalf of a parent inside an audited impersonation session.
- `TENANT_NOT_EMPTY` details return counts only, so the response carries no PII.
- Impersonation of inactive users stays blocked so deactivation remains absolute.

## Open Questions

- Q-01.03: provenance of the missing question number (spec owner; no code impact).
- Q-01.01, Q-01.02, Q-01.06, Q-01.07 (assumed 30 d): unchanged from TASK-001.
- Verify P1/P2 acceptance criteria story by story; TASK-002 took the phase status from commits and file names.
- Reconcile the source spec §8 table with the API spec (email-change, avatar/logo confirm, player availability, contexts).
