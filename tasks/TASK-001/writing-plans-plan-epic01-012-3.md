# Deactivated Trainer Hiding (01.12#3) Implementation Plan

**Task:** TASK-001

> **For Claude:** The worktree exists and the code is written. Do not re-implement Tasks 1 and 2; run `/verify`, then Task 3.

**Goal:** Close Epic-01 criterion 01.12#3 ("deactivating a trainer hides their tenant from players but never deletes data") on the two paths that still exposed the tenant: `GET /me/approvals` and the public branding cache.

**Architecture:** The pending branch of `ApprovalRepository.list_for_parent` requires an active trainer, except for rows with an unconfirmed charge. `AdminService` receives `BrandingService.forget_public` and calls it after commit when the target has a trainer profile. Design and bounds: `specs/architect-architecture.md`, H-1 and H-2.

**Tech Stack:** FastAPI, SQLAlchemy 2.x async, Redis (fakeredis in tests), pytest with a Postgres testcontainer (Docker required).

**Branch:** `feature/epic-01-012-3`, worktree `.worktrees/epic-01-012-3`, based on `61379ae` (`origin/development`). No migration, route or schema change.

---

## Done (uncommitted)

| Task | Files | Tests |
|---|---|---|
| 1. Hide pending approvals of an inactive trainer | `src/repositories/approvals.py`, `src/jobs/identity_jobs.py` | `tests/e2e/test_approval_routes.py`, `tests/integration/test_approval_service.py`, `tests/integration/test_identity_jobs.py` |
| 2. Clear the branding cache on deactivate and reactivate | `src/services/admin.py`, `src/services/factory.py` | `tests/integration/test_admin_service_status.py` |
| Specs | `specs/architect-architecture.md`, `specs/api-designer-spec.md`, `specs/MANIFEST.md` | - |

All four "Plan deltas" of the architecture section are applied.

Gates on this tree (2026-12-31): `uv run pytest -q` 1518 passed, 1 warning (`InsecureKeyLengthWarning` in a codec test); `uv run ruff check .`, `uv run ruff format --check .` and `uv run mypy src tests` clean.

## Open items

- **CONFIRM (product owner):** a request with an unconfirmed charge stays visible for a deactivated trainer (H-1).
- **Closed by review:** the `notify_parent_approval_request` job now follows H-1 for an inactive trainer (`src/jobs/identity_jobs.py`, `tests/integration/test_identity_jobs.py`).

---

## Task 3: Commit and open the pull request

Run all commands from the worktree root. Run `/verify` before the first commit.

**Step 1: Commit the approvals fix**

```bash
git add src/repositories/approvals.py src/jobs/identity_jobs.py tests/e2e/test_approval_routes.py tests/integration/test_approval_service.py tests/integration/test_identity_jobs.py
git commit -m "fix(approvals): hide a deactivated trainer's pending requests (TASK-001 US-01.12)

Co-Authored-By: Claude Sonnet 5.6 <noreply@anthropic.com>"
```

**Step 2: Commit the branding cache fix**

```bash
git add src/services/admin.py src/services/factory.py tests/integration/test_admin_service_status.py
git commit -m "fix(branding): clear the public cache on trainer deactivate and reactivate (TASK-001 US-01.12)

Co-Authored-By: Claude Sonnet 5.6 <noreply@anthropic.com>"
```

**Step 3: Commit the specs, this plan, the review findings and the verify report**

```bash
git add specs/MANIFEST.md specs/api-designer-spec.md specs/architect-architecture.md tasks/TASK-001/writing-plans-plan-epic01-012-3.md tasks/TASK-001/code-reviewer-findings.md tasks/TASK-001/verify-report.md
git commit -m "docs(tasks): record the 01.12#3 plan, design and behaviour (TASK-001)

Co-Authored-By: Claude Sonnet 5.6 <noreply@anthropic.com>"
git status --short   # expected: empty
```

**Step 4: Open the pull request** (only when the user asks; see `finishing-branch`)

Base branch `development`. The description holds the summary, the test plan (the gates above), the one open product owner decision (see "Open items"), and ends with `🤖 Generated with [Claude Code](https://claude.com/claude-code)`.
