# Epic-01 API Spec Documentation Implementation Plan

**Task:** TASK-001

> **For Claude:** Use `git-worktrees` to create isolated workspace, then implement with `coder` skill.

**Goal:** Make `specs/api-designer-spec.md` a verified, internally consistent contract for Epic-01 (auth, me, trainer, public, admin; error catalogue; switch-context token pair; resend-invite) that P0-P4 implementation can rely on.

**Architecture:** The spec already exists (40 `### [TASK-001]` sections, 39 error codes, Endpoint Index). The work is to turn its consistency rules into an executable pytest suite (`tests/specs/`) that parses the Markdown, then close the documented Open Items and reconcile the two upstream documents that still contradict it. No application code is written in this task.

**Tech Stack:** Python >= 3.14, uv, pytest, ruff, mypy. Standard library only for parsing (`re`, `pathlib`).

---

## Context for the engineer

- Spec under test: `specs/api-designer-spec.md`. Architecture: `specs/architect-architecture.md`. Index: `specs/MANIFEST.md`.
- Upstream docs: `tasks/TASK-001/requirements-analyst-requirements.md`, `tasks/TASK-001/brainstorm-design.md`.
- `pyproject.toml` has `dependencies = []` and no dev group; `tests/` does not exist.
- Project rules (`AGENTS.md`): run tests and lint before claiming completion; never read `.env` or `secrets/`; no `rm -rf`, `sudo`, `chmod 777`; no unprefixed `.md` files in `tasks/` or `specs/`.
- Spec-checking tests are characterization tests: the spec is already written, so a test that passes on first run is expected. A test that fails exposes a real spec defect, which you then fix in the spec (Tasks 6-7), not in the test.
- Test naming: `test__<component>__<behavior>()`. Structure: imports, constants, fixtures, tests, helpers.

## Known facts from a pre-check (2026-12-14)

- Every `` `UPPER_SNAKE` `` code used in the spec body is in the catalogue.
- Catalogue codes referenced only in the catalogue: `INTERNAL_ERROR`, `RATE_LIMITED`, `UNAUTHENTICATED` (cross-cutting; exempt in Task 3).
- No `status code + error_code` pair in the body contradicts the catalogue HTTP column.
- Open Items in the spec (lines 962-967) are the input for Tasks 6-7.

---

### Task 1: Test tooling and spec parser

**Files:**
- Modify: `pyproject.toml`
- Create: `tests/__init__.py`, `tests/specs/__init__.py`
- Create: `tests/specs/spec_parser.py`
- Create: `tests/specs/conftest.py`
- Test: `tests/specs/test_spec_parser.py`

**Step 1: Add dev tooling**

Run: `uv add --dev pytest ruff mypy`
Expected: `pyproject.toml` gains a `[dependency-groups] dev` entry; `uv.lock` updates.

Then append to `pyproject.toml`:

```toml
[tool.pytest.ini_options]
testpaths = ["tests"]
addopts = "-ra"

[tool.ruff]
line-length = 100
target-version = "py314"

[tool.mypy]
python_version = "3.14"
strict = true
```

**Step 2: Write the failing test**

```python
# tests/specs/test_spec_parser.py
from tests.specs.spec_parser import SpecDocument


def test__spec_parser__extracts_sections_and_catalogue(spec: SpecDocument) -> None:
    assert len(spec.sections) >= 40
    assert spec.error_catalogue["CONTEXT_NOT_LINKED"] == 404
    assert spec.error_catalogue["TOKEN_INVALID"] == 400
```

**Step 3: Run test to verify it fails**

Run: `uv run pytest tests/specs/test_spec_parser.py`
Expected: FAIL with `ModuleNotFoundError: tests.specs.spec_parser` (or fixture `spec` not found).

**Step 4: Write minimal implementation**

```python
# tests/specs/spec_parser.py
from dataclasses import dataclass
from pathlib import Path
from re import MULTILINE, compile as re_compile

SPEC_PATH = Path(__file__).resolve().parents[2] / "specs" / "api-designer-spec.md"

_HEADING = re_compile(r"^### \[TASK-(\d+)\] (.+?) \((\d{4}-\d{2}-\d{2})\)$", MULTILINE)
_CATALOGUE_ROW = re_compile(r"^\| `([A-Z_]+)` \| (\d{3}) \|", MULTILINE)


@dataclass(frozen=True)
class Section:
    task: int
    title: str
    date: str
    body: str


@dataclass(frozen=True)
class SpecDocument:
    text: str
    sections: tuple[Section, ...]
    error_catalogue: dict[str, int]


def load_spec(path: Path = SPEC_PATH) -> SpecDocument:
    text = path.read_text(encoding="utf-8")
    matches = list(_HEADING.finditer(text))
    sections: list[Section] = []
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        sections.append(Section(int(match[1]), match[2], match[3], text[match.end():end]))
    catalogue = {code: int(status) for code, status in _CATALOGUE_ROW.findall(text)}
    return SpecDocument(text, tuple(sections), catalogue)
```

```python
# tests/specs/conftest.py
from pytest import fixture

from tests.specs.spec_parser import SpecDocument, load_spec


@fixture(scope="session")
def spec() -> SpecDocument:
    return load_spec()
```

**Step 5: Run test to verify it passes**

Run: `uv run pytest tests/specs/test_spec_parser.py`
Expected: PASS.

**Step 6: Commit**

```bash
git add pyproject.toml uv.lock tests/
git commit -m "test(specs): add spec parser and pytest tooling"
```

---

### Task 2: Every Epic-01 endpoint is documented

**Files:**
- Test: `tests/specs/test_endpoint_coverage.py`

**Step 1: Write the test**

`_EXPECTED` lists `(method, needle)` pairs. A needle is a substring that must appear in a section title that also contains the method. Needles are per-endpoint so combined headings (for example `GET/POST /me/players, ...`) are covered.

```python
# tests/specs/test_endpoint_coverage.py
from pytest import mark

from tests.specs.spec_parser import SpecDocument

_EXPECTED: tuple[tuple[str, str], ...] = (
    # auth
    ("POST", "/auth/login"), ("POST", "/auth/refresh"), ("POST", "/auth/logout"),
    ("POST", "/auth/switch-context"), ("POST", "/auth/password-reset/request"),
    ("POST", "/auth/password-reset/confirm"), ("POST", "/auth/verify-email"),
    ("POST", "/auth/verify-email/resend"), ("POST", "/auth/setup"),
    ("POST", "/auth/register"), ("POST", "/auth/impersonation/exit"),
    ("POST", "/auth/email-change/confirm"),
    # me
    ("GET", "/me"), ("PATCH", "/me"), ("POST", "/me/password"), ("POST", "/me/email-change"),
    ("POST", "/me/avatar/upload-url"), ("POST", "/me/avatar/confirm"), ("GET", "/me/contexts"),
    ("GET", "/me/availability"), ("PUT", "/me/availability"),
    ("GET", "/me/coach-profile"), ("PATCH", "/me/coach-profile"),
    ("GET", "/me/players"), ("POST", "/me/players"),
    ("GET", "/me/players/{player_id}"), ("PATCH", "/me/players/{player_id}"),
    ("DELETE", "/me/players/{player_id}"),
    ("PUT", "/me/players/{player_id}/availability"),
    ("POST", "/me/players/{player_id}/trainers"),
    ("DELETE", "/me/players/{player_id}/trainers/{trainer_id}"),
    ("POST", "/me/players/{player_id}/login"),
    ("GET", "/me/approvals"), ("POST", "/me/approvals/{approval_id}/approve"),
    # trainer
    ("GET", "/trainer/share-links"), ("POST", "/trainer/share-links"),
    ("DELETE", "/trainer/share-links/{link_id}"),
    ("GET", "/trainer/players/{player_id}/availability"),
    ("GET", "/trainer/coaches"), ("GET", "/trainer/coaches/{coach_id}/availability"),
    ("POST", "/trainer/coaches/{coach_id}/deactivate"),
    ("GET", "/trainer/branding"), ("PATCH", "/trainer/branding"),
    ("POST", "/trainer/branding/logo/upload-url"), ("POST", "/trainer/branding/logo/confirm"),
    # public
    ("GET", "/public/share-links/{code}"), ("GET", "/public/trainers/{slug}/branding"),
    ("GET", "/public/coaches/{coach_id}"),
    # admin
    ("GET", "/admin/users"), ("POST", "/admin/users/trainers"),
    ("POST", "/admin/users/{user_id}/resend-invite"),
    ("GET", "/admin/users/{user_id}"), ("PATCH", "/admin/users/{user_id}"),
    ("POST", "/admin/users/{user_id}/deactivate"), ("POST", "/reactivate"),
    ("DELETE", "/admin/users/{user_id}"), ("POST", "/admin/users/{user_id}/impersonate"),
)


@mark.parametrize(("method", "needle"), _EXPECTED)
def test__spec__documents_endpoint(spec: SpecDocument, method: str, needle: str) -> None:
    titles = [section.title for section in spec.sections]
    assert any(method in title and needle in title for title in titles), f"{method} {needle}"
```

Note: `("GET", "/me")` is satisfied by any title containing `GET` and `/me`; it is a weak check. Tighten it in Step 3 only if Task 8 finds a gap.

**Step 2: Run test**

Run: `uv run pytest tests/specs/test_endpoint_coverage.py`
Expected: PASS for all parameters. Any FAIL names the undocumented endpoint: add its `### [TASK-001]` section to the spec (Task 6) before continuing.

**Step 3: Commit**

```bash
git add tests/specs/test_endpoint_coverage.py
git commit -m "test(specs): assert every Epic-01 endpoint has a spec section"
```

---

### Task 3: Error catalogue integrity

**Files:**
- Test: `tests/specs/test_error_catalogue.py`

**Step 1: Write the test**

```python
# tests/specs/test_error_catalogue.py
from http import HTTPStatus
from re import compile as re_compile

from tests.specs.spec_parser import SpecDocument

_CODE_WITH_STATUS = re_compile(r"(\d{3}) `([A-Z][A-Z_]{3,})`")
_CODE_ANYWHERE = re_compile(r"`([A-Z][A-Z_]{3,})`")
_HTTP_METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE"}
# Raised by the framework or by cross-cutting handlers; no single endpoint owns them.
_CROSS_CUTTING = {"INTERNAL_ERROR", "RATE_LIMITED", "UNAUTHENTICATED"}
_REQUIRED_CODES = {"CONTEXT_NOT_LINKED", "TOKEN_INVALID", "PASSWORD_CHANGE_REQUIRED",
                   "INVALID_STATE_TRANSITION", "AUDIT_UNAVAILABLE", "REFRESH_REUSE_DETECTED"}


def test__error_catalogue__status_codes_are_valid_http(spec: SpecDocument) -> None:
    valid = {status.value for status in HTTPStatus}
    assert {s for s in spec.error_catalogue.values()} <= valid


def test__error_catalogue__contains_required_codes(spec: SpecDocument) -> None:
    assert _REQUIRED_CODES <= spec.error_catalogue.keys()


def test__error_catalogue__every_referenced_code_is_catalogued(spec: SpecDocument) -> None:
    referenced = set(_CODE_ANYWHERE.findall(spec.text)) - _HTTP_METHODS
    assert referenced - spec.error_catalogue.keys() == set()


def test__error_catalogue__body_status_matches_catalogue(spec: SpecDocument) -> None:
    mismatches = [
        (status, code)
        for status, code in _CODE_WITH_STATUS.findall(spec.text)
        if code in spec.error_catalogue and spec.error_catalogue[code] != int(status)
    ]
    assert mismatches == []


def test__error_catalogue__every_code_is_used_by_an_endpoint(spec: SpecDocument) -> None:
    section_text = "\n".join(section.body for section in spec.sections)
    unused = {
        code for code in spec.error_catalogue
        if code not in _CROSS_CUTTING and f"`{code}`" not in section_text
    }
    assert unused == set()
```

**Step 2: Run test**

Run: `uv run pytest tests/specs/test_error_catalogue.py`
Expected: PASS. If `every_code_is_used_by_an_endpoint` fails, either an endpoint section omits a code it can raise (add it) or the code is dead (remove it from the catalogue and `ErrorCode` plan in `architect-architecture.md`).

**Step 3: Commit**

```bash
git add tests/specs/test_error_catalogue.py
git commit -m "test(specs): enforce error catalogue integrity"
```

---

### Task 4: Required contract points (switch-context pair, resend-invite)

**Files:**
- Test: `tests/specs/test_contract_points.py`

**Step 1: Write the test**

```python
# tests/specs/test_contract_points.py
from tests.specs.spec_parser import SpecDocument, Section


def test__switch_context__returns_token_pair_and_takes_refresh_token(spec: SpecDocument) -> None:
    section = _section(spec, "POST /auth/switch-context")
    assert "refresh_token: str" in section.body
    assert "**Response:** `TokenPair`" in section.body
    assert "`CONTEXT_NOT_LINKED`" in section.body
    assert "replace **both** tokens" in section.body


def test__resend_invite__is_admin_only_202_with_deterministic_job_id(spec: SpecDocument) -> None:
    section = _section(spec, "POST /admin/users/{user_id}/resend-invite")
    assert "202" in section.body
    assert "status=pending" in section.body
    assert "job_id=send_trainer_invite:{ott_id}" in section.body
    assert "INVALID_STATE_TRANSITION" in section.body


def test__refresh__documents_grace_window_and_reuse(spec: SpecDocument) -> None:
    section = _section(spec, "POST /auth/refresh")
    assert "REFRESH_REUSE_DETECTED" in section.body
    assert "5 s" in section.body


def test__conventions__tenant_only_via_jwt_claim(spec: SpecDocument) -> None:
    assert "No `X-Trainer-Id` header" in spec.text
    assert "returns `404`, never `403`" in spec.text


def test__conventions__forced_password_change_allowlist(spec: SpecDocument) -> None:
    row = next(line for line in spec.text.splitlines() if line.startswith("| Forced password change"))
    for route in ("POST /me/password", "POST /auth/setup", "POST /auth/logout", "GET /me"):
        assert route in row


def _section(spec: SpecDocument, title_prefix: str) -> Section:
    return next(section for section in spec.sections if section.title.startswith(title_prefix))
```

**Step 2: Run test**

Run: `uv run pytest tests/specs/test_contract_points.py`
Expected: PASS.

**Step 3: Commit**

```bash
git add tests/specs/test_contract_points.py
git commit -m "test(specs): pin switch-context pair and resend-invite contract"
```

---

### Task 5: Schema safety rules

**Files:**
- Test: `tests/specs/test_schema_rules.py`

**Step 1: Write the test**

Rules: every `*Request`/`*Confirm`/`Update*` class extends `StrictRequest`; no response class declares a secret field.

```python
# tests/specs/test_schema_rules.py
from re import MULTILINE, compile as re_compile

from tests.specs.spec_parser import SpecDocument

_CLASS = re_compile(r"^class (\w+)\(([\w, .=]+)\):", MULTILINE)
_REQUEST_SUFFIXES = ("Request", "Confirm")
_FORBIDDEN_RESPONSE_FIELDS = ("password_hash", "token_hash", "grace_ciphertext", "ip_hash", "ua_hash")
# Request-like names that are legitimately not StrictRequest subclasses.
_REQUEST_EXEMPT: set[str] = set()


def test__schemas__request_models_extend_strict_request(spec: SpecDocument) -> None:
    offenders = [
        name for name, bases in _CLASS.findall(spec.text)
        if (name.endswith(_REQUEST_SUFFIXES) or name.startswith(("Update", "AdminUpdate", "Create")))
        and name not in _REQUEST_EXEMPT
        and "StrictRequest" not in bases
        and not any(base.strip() in _strict_descendants(spec) for base in bases.split(","))
    ]
    assert offenders == []


def test__schemas__responses_do_not_declare_secret_fields(spec: SpecDocument) -> None:
    for name, _bases in _CLASS.findall(spec.text):
        if name.endswith(_REQUEST_SUFFIXES):
            continue
        block = _class_block(spec.text, name)
        for field in _FORBIDDEN_RESPONSE_FIELDS:
            assert f"{field}:" not in block, f"{name} declares {field}"


def _strict_descendants(spec: SpecDocument) -> set[str]:
    return {name for name, bases in _CLASS.findall(spec.text) if "StrictRequest" in bases}


def _class_block(text: str, name: str) -> str:
    start = text.index(f"class {name}(")
    end = text.find("\n\n", start)
    return text[start : end if end != -1 else len(text)]
```

**Step 2: Run test**

Run: `uv run pytest tests/specs/test_schema_rules.py`
Expected: PASS. A failure names the offending class; fix it in the spec.

**Step 3: Commit**

```bash
git add tests/specs/test_schema_rules.py
git commit -m "test(specs): enforce strict request models and no secret fields"
```

---

### Task 6: Spec Open Items resolved in the spec

**Files:**
- Modify: `specs/api-designer-spec.md` (section `## Open Items`, and `PATCH /me` section)
- Modify: `specs/MANIFEST.md` (Last Updated column only)
- Test: `tests/specs/test_open_items.py`

Decisions below are proposals. Items marked DECISION need user confirmation before editing; if there is no answer, keep the current default and leave the item in Open Items with an owner.

1. **`PATCH /me` null semantics.** The `PATCH /me` section already states "explicit `null` clears `phone` and `school` only". Document the implementation rule (`model_fields_set`, not `is None`) in that section and move the item out of Open Items into a "Test obligations" line.
2. **Error catalogue vs spec section 9 / Conv section 5.** Those source files are not in the repo. DECISION: keep the catalogue in this spec as the source of truth and record "reconcile when the source is available" as a P0 task owned by `core/errors.py`.
3. **`POST /me/players/{id}/login` phase.** DECISION: pull it from P4 into P2 (its Players CRUD dependency is P2) or keep P4. Default if unanswered: keep P4. Update the Endpoint Index row accordingly.
4. **G-16 (cp314 wheels).** Not an API concern; remove from this spec's Open Items and keep it in `brainstorm-design.md` only (no duplication, per `AGENTS.md`).

**Step 1: Write the failing test**

```python
# tests/specs/test_open_items.py
from tests.specs.spec_parser import SpecDocument


def test__open_items__patch_me_null_rule_is_documented_in_section(spec: SpecDocument) -> None:
    section = next(s for s in spec.sections if s.title.startswith("PATCH /me"))
    assert "model_fields_set" in section.body


def test__open_items__no_stale_items_remain(spec: SpecDocument) -> None:
    open_items = spec.text.split("## Open Items", maxsplit=1)[1]
    assert "G-16" not in open_items
    assert "PATCH /me` explicit `null`" not in open_items
```

**Step 2: Run test to verify it fails**

Run: `uv run pytest tests/specs/test_open_items.py`
Expected: FAIL (`model_fields_set` is currently only in Open Items; G-16 is still listed).

**Step 3: Edit the spec**

- In the `### [TASK-001] PATCH /me` section add: "Implementation rule: distinguish an omitted field from an explicit `null` with `model_fields_set`, never `is None`. E2E test: PATCH `{"phone": null}` clears it; PATCH `{}` changes nothing."
- Rewrite `## Open Items` to contain only: the catalogue reconciliation item (owner: P0 `core/errors.py`) and the `/me/players/{id}/login` phase item (or its resolution).

**Step 4: Run test to verify it passes**

Run: `uv run pytest tests/specs/test_open_items.py`
Expected: PASS.

**Step 5: Commit**

```bash
git add specs/api-designer-spec.md specs/MANIFEST.md tests/specs/test_open_items.py
git commit -m "docs(specs): resolve API spec open items for TASK-001"
```

---

### Task 7: Reconcile upstream documents with the spec

The requirements doc still describes the pre-design API. The spec (and `MANIFEST.md` Key Decisions) win; update the older documents instead of duplicating.

**Files:**
- Modify: `tasks/TASK-001/requirements-analyst-requirements.md` (Endpoints table, around lines 198-213)
- Test: `tests/specs/test_upstream_consistency.py`

Discrepancies found:
- Requirements list `PUT /me/avatar`; spec uses `POST /me/avatar/upload-url` + `/confirm` (D-10).
- Requirements omit `/auth/switch-context`, `/auth/setup`, `/auth/email-change/confirm`, `/me/password`, `/me/coach-profile`, `/me/players/{id}/login`, `/trainer/coaches*`, `/public/coaches/{id}`, `/admin/users/{id}/resend-invite`.
- Requirements list `auth` jobs without `send_trainer_invite` resend route.

**Step 1: Write the failing test**

```python
# tests/specs/test_upstream_consistency.py
from pathlib import Path

REQUIREMENTS = (
    Path(__file__).resolve().parents[2]
    / "tasks" / "TASK-001" / "requirements-analyst-requirements.md"
)
_MUST_MENTION = (
    "/auth/switch-context", "/auth/setup", "/auth/email-change/confirm", "/me/password",
    "/me/coach-profile", "/me/avatar/upload-url", "/trainer/coaches",
    "/public/coaches/{id}", "/admin/users/{id}/resend-invite",
)


def test__requirements__endpoint_table_lists_spec_endpoints() -> None:
    text = REQUIREMENTS.read_text(encoding="utf-8")
    assert [needle for needle in _MUST_MENTION if needle not in text] == []


def test__requirements__no_obsolete_put_avatar() -> None:
    assert "PUT `/me/avatar`" not in REQUIREMENTS.read_text(encoding="utf-8")
```

**Step 2: Run test to verify it fails**

Run: `uv run pytest tests/specs/test_upstream_consistency.py`
Expected: FAIL listing the missing endpoints and the obsolete `PUT /me/avatar`.

**Step 3: Edit the Endpoints table**

Replace the `me` and `trainer`/`public`/`admin` rows with the spec's set (reference the spec for details instead of copying schemas):

```markdown
| auth | POST `/auth/switch-context`, `/auth/setup`, `/auth/email-change/confirm` | Context, trainer setup, email change | P1/P2 |
| me | GET/PATCH `/me`; POST `/me/password`, `/me/email-change`; POST `/me/avatar/upload-url`, `/me/avatar/confirm`; GET `/me/contexts` | Own profile | P1/P2 |
| me | GET/PATCH `/me/coach-profile`; POST `/me/players/{id}/login` | Coach profile, child login | P2/P4 |
| trainer | GET `/trainer/coaches`, `/trainer/coaches/{id}/availability`; POST `/trainer/coaches/{id}/deactivate` | Coach organisation (D-08) | P2 |
| trainer | POST `/trainer/branding/logo/upload-url`, `/trainer/branding/logo/confirm` | Logo upload | P4 |
| public | GET `/public/coaches/{id}` | Public coach profile | P2 |
| admin | POST `/admin/users/{id}/resend-invite` | Re-issue trainer invite | P3 |
```

Delete `PUT /me/avatar` from the existing `me` row. Add the line: "Authoritative HTTP contract: `specs/api-designer-spec.md`."

**Step 4: Run test to verify it passes**

Run: `uv run pytest tests/specs/test_upstream_consistency.py`
Expected: PASS.

**Step 5: Commit**

```bash
git add tasks/TASK-001/requirements-analyst-requirements.md tests/specs/test_upstream_consistency.py
git commit -m "docs(task-001): align requirements endpoint table with API spec"
```

---

### Task 8: OpenAPI export check (optional hardening, DECISION)

Skip unless the user wants the spec validated against a generated OpenAPI document. FastAPI is not installed and `src/` is empty, so this belongs to P0 of the implementation plan, not to this task. Record it as a hand-off in the Context Summary instead of building it now (YAGNI).

---

### Task 9: Final verification (DoD, Standard tier)

**Files:** none modified.

**Step 1: Run the full suite**

Run: `uv run pytest`
Expected: all tests PASS.

**Step 2: Lint, format, types**

Run: `uv run ruff check . && uv run ruff format --check . && uv run mypy tests`
Expected: no findings. Fix any finding in the test files (for example sort imports, add return types).

**Step 3: Naming and index check**

Run: `ls tasks/TASK-001 specs`
Expected: every `.md` carries a skill prefix (`brainstorm-`, `requirements-analyst-`, `writing-plans-`, `architect-`, `api-designer-`) except `MANIFEST.md` / `README.md`.

**Step 4: Confirm `MANIFEST.md`**

Check that the `api-designer-spec.md` row shows `2026-12-14 (TASK-001)` or the actual edit date, and that Key Decisions still list switch-context token pair and resend-invite.

**Step 5: Commit any fixes**

```bash
git add -A tests specs tasks pyproject.toml uv.lock
git commit -m "chore(task-001): finalise API spec verification"
```

Do not commit `.env` or `secrets/`; `git add -A` is limited to the paths above.

---

## Risks and notes

- Markdown-parsing tests are coupled to heading format `### [TASK-N] METHOD /path (YYYY-MM-DD)`. Later tasks append sections in the same format, so the parser keeps working; changing the format requires editing `spec_parser.py`.
- `test__schemas__request_models_extend_strict_request` uses a regex over fenced code, not an AST. It is a guard, not a proof; the real enforcement is the `extra="forbid"` base class in `src/api/v1/common/schemas.py` during P0.
- Tests that assert exact phrases (Task 4) will fail on harmless rewording. Keep phrases short and update them with the spec.

Plan complete and saved to `tasks/TASK-001/writing-plans-plan.md`.
