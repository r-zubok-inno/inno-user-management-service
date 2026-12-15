# Epic-01 Spec Delta Analysis (TASK-002)

## Overview

Delta analysis of the Epic-01 spec against `tasks/TASK-001/requirements-analyst-requirements.md`.
TASK-001 already decomposes the full epic (phases P0-P4, gaps G-01..G-17). This document does **not**
re-decompose it. It records (1) spec defects TASK-001 did not capture, (2) decisions taken in this
session, (3) implementation status vs. the TASK-001 phases, and (4) the remaining work and its
prerequisites.

## Source

- `python-accelerator/Task/Epics/Epic-01_User_Management_Authentication_SPEC.md` (cited as `§N`)
- `tasks/TASK-001/requirements-analyst-requirements.md` (cited as `T1`)

## Decisions taken (2026-12-15)

| ID | Decision | Effect |
|:---|:---|:---|
| D-01 | **Q-01.05:** keep assumption. Email verification gates purchase and ShareLink redemption, not login. | No login gate; auth dependency exposes `email_verified`. |
| D-02 | **Q-01.04:** all 7 emails in §12 are required at launch. | Job list in §12 stays as written; no deferral of `notify_*` jobs. |
| D-03 | TASK-002 scope = delta only; TASK-001 remains the decomposition of record. | No duplicate task breakdown. |

## Spec defects not captured in TASK-001

| ID | Defect | Location | Proposed resolution |
|:---|:---|:---|:---|
| N-01 | `POST /me/email-change` is absent from the **source spec** §8 table. Already specified in `specs/api-designer-spec.md` (TASK-001). | §8 vs US-01.11 | No repo action. Fix the source spec table. |
| N-02 | Avatar and logo confirm endpoints are absent from the **source spec** §8. Already specified in `specs/api-designer-spec.md` as `upload-url` + `confirm`. | §8 vs US-01.11/14 | No repo action. Fix the source spec table. |
| N-03 | `PUT /me/players/{id}/availability` is absent from the **source spec** §8. Already specified in `specs/api-designer-spec.md`. | §8 vs US-01.09 | No repo action. Fix the source spec table. |
| N-04 | Latency targets conflict: §2 says p95 < 200 ms for profile GETs, §13 says p95 < 100 ms for `GET /me`. | §2 vs §13 | Treat 100 ms as the binding target for `GET /me`; 200 ms for other profile GETs. |
| N-05 | §14 skips Q-01.03; the numbering suggests a dropped question. | §14 | Ask the spec owner whether a question was removed. No code impact. |
| N-06 | Permission matrix gives `super_admin` a check for "Create dependent profile" and "Approve child purchase", but the model has no owning parent for such an action (`owner_user_id` is a player account). Likely unintended. | §6 | **Decided 2026-12-15:** both are ❌ (403); see brainstorm-design.md. |
| N-07 | US-01.01 writes through `AuditService` (Epic-07) while §5 states "Required before: none". | §5 vs US-01.01 | Already handled by T1 G-17 (minimal `audit_log` in this repo). Update §5 wording in the source spec. |
| N-08 | In-scope items without user stories: password reset, email verification, forced password change, camp-submission registration, `GET /me/contexts`, `GET /me/approvals`. | §3 vs §9 | All except camp registration (stub, T1 G-06) have contracts in `specs/api-designer-spec.md`. `GET /me/approvals` acceptance criteria settled in brainstorm-design.md. |

## Implementation status vs. TASK-001 phases

Evidence: `git log` (merge of PR #3 `feature/epic-01-p2`), `src/` layout, migrations `0001`-`0003`,
233 passing tests at commit `4f33d81`.

| Phase | Status | Evidence |
|:---|:---|:---|
| P0 Scaffolding | Done | `src/core`, `src/db`, Alembic, error handler |
| P1 Auth core | Done (verify route-by-route) | `src/api/v1/auth`, `src/api/v1/me`, `services/auth.py`, `sessions.py` |
| P2 Profile graph | Done per merged PR #3 | `services/players.py`, `repositories/players.py`, `tenancy.py`, migration `0002` |
| P3 Admin | Not started | No `src/api/v1/admin/` |
| P4 Child & branding | Not started (child login pulled into P2, see plan-p2 D7) | No approvals, branding, camp conversion |

Unverified: the phase-to-story mapping was taken from commit messages and file names, not from running
each acceptance criterion. Run `/verify` or a story-level audit before treating P1/P2 as closed.

## Remaining work (inputs for `/writing-plans`)

| Phase | Stories | Prerequisites |
|:---|:---|:---|
| P3 Admin | US-01.01, 07, 12, 13 | G-03 (setup token endpoint), G-17 (audit), N-06 |
| P4 Child & branding | US-01.05, 06 (remainder), 14; camp conversion | `idempotency_keys` table, N-02, N-08, G-06 |
| Carry-over from TASK-001 review | See below | none |

Carry-over minors from the TASK-001 code review (not fixed):
- Unreachable `if value is None` branch in `_known_timezone` (`src/api/v1/me/schemas.py`).
- OpenAPI marks `first_name`, `last_name`, `timezone` nullable though `null` is rejected.
- Same null-guard validator needed on the players PATCH schema.
- `value: object` annotation conflicts with the "avoid `object`" rule.

## Validation Checklist

- [x] All functional requirements mapped to tasks (via T1)
- [x] Happy path covered (T1)
- [x] Error cases identified (spec error codes, T1)
- [x] Edge cases considered (concurrency, reuse detection, T1 G-09/G-10)
- [x] Security requirements addressed (T1 §Security Requirements)
- [x] Performance requirements noted (N-04 reconciles the conflict)
- [x] Testing strategy defined (T1 §Testing Tasks)
- [ ] Phase status verified story-by-story (not done; see Unverified)

## Gap Analysis

- [x] N-01..N-03: contracts already in `specs/api-designer-spec.md`; only the source spec table is incomplete.
- [ ] N-04: record the binding latency targets.
- [ ] N-05: Q-01.03 provenance (spec owner).
- [x] N-06: decided (403).
- [x] N-08: covered by API spec and brainstorm-design.md.
- [ ] Open from T1, unchanged: Q-01.01, Q-01.02, Q-01.06, Q-01.07 (assumed 30 d), G-02, G-04, G-05, G-08, G-12..G-15.
