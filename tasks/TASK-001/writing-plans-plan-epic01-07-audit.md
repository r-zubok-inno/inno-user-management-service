# Impersonation Audit Gaps (01.07#5, 01.07#6) Implementation Plan

**Task:** TASK-001

> **For Claude:** Use `git-worktrees` to create isolated workspace, then implement with `coder` skill.

**Goal:** No impersonated request can skip the `impersonation.request` audit row or `X-Impersonated-By`, neither through extra whitespace in `Authorization` nor through `POST /auth/refresh`.

**Architecture:** The audit middleware splits the header with `get_authorization_scheme_param`, the function `HTTPBearer` uses, so both always see the same token. `POST /auth/refresh` carries no access token, so the middleware cannot see it: `AuthService` writes the audit row inside the rotation transaction, and the route adds the header.

**Tech Stack:** FastAPI, Starlette middleware, SQLAlchemy 2.x async, pytest (`httpx.AsyncClient`). No migration, no new dependency.

**Base:** `development` at `38a1e63` (1518 tests). Branch: `feature/epic-01-07-audit`.

---

## Decision: `POST /auth/refresh` on an impersonation session is audited

| Option | For | Against |
|:---|:---|:---|
| A. Do not audit, document it | No code. Literal reading of 01.07#5 holds: the request has no `act` claim, only an opaque refresh token | An admin can mint new `act` tokens with no trace. The response of an impersonated session has no banner header (01.07#6) |
| **B. Audit in the rotation transaction (chosen)** | Every token issued to an impersonation session is recorded. Fail-closed by atomicity: no row, no rotation. One extra `INSERT` on impersonation refreshes only | `AuthService.refresh` gets one new argument |
| C. Audit in the middleware | One place for all audit rows | The middleware would have to read the body, hash the token and query the DB before every refresh |

Rules that follow from B:

- Same row shape as the middleware: action `impersonation.request`, `actor_user_id` = target, `act_user_id` = admin, metadata `method` and `path`.
- A grace replay also returns a new access token, so it is audited too.
- A refused refresh (`401`) issues nothing and writes no impersonation row. Reuse detection keeps its own `refresh.reuse_detected` row, which carries `act_user_id` = admin (NULL for ordinary families).
- `X-Impersonated-By` is set on the successful response only. Error responses of this route have no verified `act`.
- An audit write failure here is a `500` (same transaction as the rotation), not `503 AUDIT_UNAVAILABLE`. The presented token stays usable.
- If a client also sends an `act` access token in `Authorization`, the middleware writes its own row. Two rows are correct: two credentials were presented.

`/auth/logout` and `/auth/switch-context` need a Bearer token, so the middleware already covers them.

## Acceptance mapping

| Criterion | Task |
|:---|:---|
| 01.07#5, #6: extra whitespace after `Bearer` | 1 |
| 01.07#5, #6: refresh of an impersonation session | 2 |
| Specs | 3 |

Tests need Docker (testcontainers).

---

### Task 1: Parse `Authorization` as FastAPI does

**Files:**
- Modify: `src/api/impersonation.py` (`_impersonation_claims`)
- Test: `tests/e2e/test_impersonation_audit.py`

**Step 1: Write the failing test**

`mark` is already imported. Add after `test__impersonation_audit__request_is_audited_before_handler_and_header_is_set`:

```python
@mark.parametrize(
    "authorization",
    ["Bearer  {token}", "bearer    {token}", "Bearer \t{token}"],
)
async def test__impersonation_audit__extra_whitespace_after_scheme_is_still_audited(
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    builder: ServiceBuilder,
    authorization: str,
) -> None:
    admin = await create_admin(db_session, hasher)
    target = await create_user(db_session, hasher, email="player@example.com")
    admin_id = admin.id
    started = await builder.impersonation().start(
        admin_id=admin.id, target_id=target.id, reason="support ticket", ctx=make_ctx()
    )
    header = authorization.format(token=started.tokens.access_token)

    response = await client.get(_ME, headers={"Authorization": header})

    rows = await _audit_rows(db_session)
    assert response.status_code == HTTPStatus.OK
    assert response.headers["X-Impersonated-By"] == str(admin_id)
    assert [(row.act_user_id, row.metadata_) for row in rows] == [
        (admin_id, {"method": "GET", "path": _ME})
    ]
```

**Step 2: Run test to verify it fails**

Run: `uv run pytest tests/e2e/test_impersonation_audit.py -k extra_whitespace`
Expected: 3 FAILED with `KeyError: 'x-impersonated-by'`. The status is 200: the route authenticates, the middleware does not.

**Step 3: Write minimal implementation**

In `src/api/impersonation.py` add the import:

```python
from fastapi.security.utils import get_authorization_scheme_param
```

Replace the first lines of `_impersonation_claims`:

```python
def _impersonation_claims(request: Request, state: AppState) -> AccessClaims | None:
    # The split HTTPBearer uses: any difference lets a request authenticate without an audit row.
    scheme, token = get_authorization_scheme_param(request.headers.get("authorization"))
    if scheme.lower() != "bearer" or not token:
        return None
```

**Step 4: Run tests**

Run: `uv run pytest tests/e2e/test_impersonation_audit.py`
Expected: PASS

**Step 5: Commit**

```bash
git add src/api/impersonation.py tests/e2e/test_impersonation_audit.py
git commit -m "fix(impersonation): parse Authorization as HTTPBearer does (TASK-001 US-01.07)"
```

---

### Task 2: Audit the refresh of an impersonation session

**Files:**
- Modify: `src/services/audit.py`, `src/services/sessions.py` (`IssuedTokens`, `access_for`), `src/services/auth.py` (`refresh`, `_refresh_in_transaction`), `src/services/sessions.py` (`_handle_consumed`)
- Modify: `src/api/deps.py` (`get_request_metadata`)
- Modify: `src/api/impersonation.py`, `src/api/v1/auth/routes.py` (`refresh`)
- Test: `tests/e2e/test_impersonation_audit.py`, `tests/integration/test_auth_service_sessions.py`

**Step 1: Write the failing tests**

In `tests/e2e/test_impersonation_audit.py` add imports:

```python
from datetime import timedelta

from tests.fakes.clock import FrozenClock
from tests.helpers import audit_rows  # extend the existing `tests.helpers` import
```

Add the constant next to `_ME`:

```python
_REFRESH = "/api/v1/auth/refresh"
_EXIT = "/api/v1/auth/impersonation/exit"
```

Append the tests at the end of the module:

```python
async def test__impersonation_audit__refresh_is_audited_and_header_is_set(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, builder: ServiceBuilder
) -> None:
    admin = await create_admin(db_session, hasher)
    target = await create_user(db_session, hasher, email="player@example.com")
    admin_id, target_id = admin.id, target.id
    started = await builder.impersonation().start(
        admin_id=admin_id, target_id=target_id, reason="support ticket", ctx=make_ctx()
    )

    response = await client.post(_REFRESH, json={"refresh_token": started.tokens.refresh_token})

    rows = await _audit_rows(db_session)
    assert response.status_code == HTTPStatus.OK
    assert response.headers["X-Impersonated-By"] == str(admin_id)
    assert [(r.actor_user_id, r.act_user_id, r.target_id, r.metadata_) for r in rows] == [
        (target_id, admin_id, target_id, {"method": "POST", "path": _REFRESH})
    ]


async def test__impersonation_audit__replayed_refresh_is_audited_again(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, builder: ServiceBuilder
) -> None:
    admin = await create_admin(db_session, hasher)
    target = await create_user(db_session, hasher, email="player@example.com")
    admin_id = admin.id
    started = await builder.impersonation().start(
        admin_id=admin_id, target_id=target.id, reason="support ticket", ctx=make_ctx()
    )
    body = {"refresh_token": started.tokens.refresh_token}

    await client.post(_REFRESH, json=body)
    replayed = await client.post(_REFRESH, json=body)

    rows = await _audit_rows(db_session)
    assert replayed.headers["X-Impersonated-By"] == str(admin_id)
    assert [row.act_user_id for row in rows] == [admin_id, admin_id]


async def test__impersonation_audit__ordinary_refresh_is_not_audited(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    await create_user(db_session, hasher, email="player@example.com")
    tokens = await login(client, "player@example.com")

    response = await client.post(_REFRESH, json={"refresh_token": tokens["refresh_token"]})

    assert response.status_code == HTTPStatus.OK
    assert "X-Impersonated-By" not in response.headers
    assert await _audit_rows(db_session) == []


async def test__impersonation_audit__refresh_audit_failure_keeps_the_token_unused(
    app_state: AppState,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    builder: ServiceBuilder,
    clock: FrozenClock,
    mocker: MockerFixture,
) -> None:
    admin = await create_admin(db_session, hasher)
    target = await create_user(db_session, hasher, email="player@example.com")
    started = await builder.impersonation().start(
        admin_id=admin.id, target_id=target.id, reason="support ticket", ctx=make_ctx()
    )
    body = {"refresh_token": started.tokens.refresh_token}
    record = mocker.patch(
        "src.services.auth.AuditService.record", side_effect=SQLAlchemyError("down")
    )
    transport = ASGITransport(app=create_app(app_state), raise_app_exceptions=False)

    async with AsyncClient(transport=transport, base_url="http://test") as http:
        failed = await http.post(_REFRESH, json=body)
        mocker.stop(record)
        clock.advance(timedelta(seconds=30))  # past the grace window: a consumed token is reuse
        retried = await http.post(_REFRESH, json=body)

    assert failed.status_code == HTTPStatus.INTERNAL_SERVER_ERROR
    assert retried.status_code == HTTPStatus.OK


async def test__impersonation_audit__refused_refresh_of_closed_session_is_not_audited(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, builder: ServiceBuilder
) -> None:
    admin = await create_admin(db_session, hasher)
    target = await create_user(db_session, hasher, email="player@example.com")
    started = await builder.impersonation().start(
        admin_id=admin.id, target_id=target.id, reason="support ticket", ctx=make_ctx()
    )
    exited = await client.post(_EXIT, headers=bearer(started.tokens.access_token))
    rows_before = await _audit_rows(db_session)

    response = await client.post(_REFRESH, json={"refresh_token": started.tokens.refresh_token})

    assert exited.status_code == HTTPStatus.NO_CONTENT
    assert response.status_code == HTTPStatus.UNAUTHORIZED
    assert response.json()["error_code"] == ErrorCode.REFRESH_INVALID
    assert "X-Impersonated-By" not in response.headers
    # The exit request itself is audited; the refused refresh adds nothing.
    assert [row.metadata_ for row in await _audit_rows(db_session)] == [
        row.metadata_ for row in rows_before
    ]


async def test__impersonation_audit__reused_refresh_records_admin_on_security_event_only(
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    builder: ServiceBuilder,
    clock: FrozenClock,
) -> None:
    admin = await create_admin(db_session, hasher)
    target = await create_user(db_session, hasher, email="player@example.com")
    admin_id, target_id = admin.id, target.id
    started = await builder.impersonation().start(
        admin_id=admin_id, target_id=target_id, reason="support ticket", ctx=make_ctx()
    )
    body = {"refresh_token": started.tokens.refresh_token}
    await client.post(_REFRESH, json=body)
    clock.advance(timedelta(seconds=30))  # past the grace window: a consumed token is reuse

    response = await client.post(_REFRESH, json=body)

    reuse_rows = await audit_rows(db_session, "refresh.reuse_detected")
    assert response.status_code == HTTPStatus.UNAUTHORIZED
    assert response.json()["error_code"] == ErrorCode.REFRESH_REUSE_DETECTED
    assert "X-Impersonated-By" not in response.headers
    assert [(row.actor_user_id, row.act_user_id) for row in reuse_rows] == [(target_id, admin_id)]
    assert len(await _audit_rows(db_session)) == 1  # only the successful refresh
```

**Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/e2e/test_impersonation_audit.py -k refresh`
Expected: 4 FAILED (no header, no rows, `200 != 500`, and no admin on the reuse row). `ordinary_refresh_is_not_audited` and `refused_refresh_of_closed_session_is_not_audited` pass: they are guards against over-auditing.

If `mocker.stop(record)` is not available in the pinned `pytest-mock`, use `mocker.stopall()`.

**Step 3: Write minimal implementation**

`src/services/audit.py`, after the imports:

```python
IMPERSONATION_REQUEST_ACTION = "impersonation.request"
```

`src/api/impersonation.py`: import it from `src.services.audit` and use it in `_record_request` instead of the literal. In the same function, pass `metadata=get_request_metadata(request)`, imported from `src.api.deps`.

`src/api/deps.py`, after `RequestContextDep`:

```python
def get_request_metadata(request: Request) -> dict[str, str]:
    """Audit metadata of a request. Every `impersonation.request` row must have this shape."""
    return {"method": request.method, "path": request.url.path}
```

`src/services/sessions.py`: add the last field to `IssuedTokens`, and pass it in `access_for`:

```python
    trainer_id: UUID | None
    act_user_id: UUID | None = None  # set only for impersonation families
```

```python
        return IssuedTokens(
            access,
            refresh_token,
            self._codec.ttl_seconds(expires_at),
            trainer_id,
            act_user_id,
        )
```

`src/services/auth.py`: import `Mapping` from `collections.abc` and `IMPERSONATION_REQUEST_ACTION` from `src.services.audit` (extend the existing import lines).

```python
    async def refresh(
        self, presented: str, ctx: RequestContext, *, request_metadata: Mapping[str, str]
    ) -> IssuedTokens:
        async with self._uow.begin():
            result = await self._refresh_in_transaction(presented, ctx, request_metadata)
        # Raise only after commit, otherwise the family revocation would roll back.
        if isinstance(result, DomainError):
            raise result
        return result
```

In `_refresh_in_transaction`, add the parameter `request_metadata: Mapping[str, str]` and, after the `user is None` check:

```python
        # No access token here, so the audit middleware cannot see this request (01.07#5).
        if outcome.act_user_id is not None:
            self._audit.record(
                IMPERSONATION_REQUEST_ACTION,
                actor_user_id=user.id,
                act_user_id=outcome.act_user_id,
                target_type="user",
                target_id=user.id,
                metadata=request_metadata,
                ctx=ctx,
            )
```

`src/services/sessions.py`, in `_handle_consumed`: pass `act_user_id=row.act_user_id` to the `refresh.reuse_detected` record.

`src/api/v1/auth/routes.py`: import `Request` from `fastapi`, `get_request_metadata` from `src.api.deps` and `IMPERSONATED_BY_HEADER` from `src.api.middleware`, then:

```python
async def refresh(
    body: RefreshRequest,
    request: Request,
    response: Response,
    ctx: RequestContextDep,
    service: _AuthServiceDep,
) -> TokenPair:
    tokens = await service.refresh(
        body.refresh_token, ctx, request_metadata=get_request_metadata(request)
    )
    if tokens.act_user_id is not None:
        response.headers[IMPERSONATED_BY_HEADER] = str(tokens.act_user_id)
    return to_token_pair(tokens)
```

`tests/integration/test_auth_service_sessions.py`: add the constant

```python
_REQUEST = {"method": "POST", "path": "/api/v1/auth/refresh"}
```

and pass `request_metadata=_REQUEST` to every `service.refresh(...)` call (lines 126, 130, 132, 156, 158, 180).

**Step 4: Run tests**

Run: `uv run pytest tests/e2e/test_impersonation_audit.py tests/e2e/test_impersonation_routes.py tests/integration/test_auth_service_sessions.py`
Expected: PASS

**Step 5: Commit**

```bash
git add src/services src/api tests/e2e/test_impersonation_audit.py tests/integration/test_auth_service_sessions.py
git commit -m "fix(impersonation): audit the refresh of an impersonation session (TASK-001 US-01.07)"
```

---

### Task 3: Record the behaviour and verify

**Files:**
- Modify: `specs/api-designer-spec.md`, `specs/architect-architecture.md`, `specs/MANIFEST.md`

**Step 1: `specs/api-designer-spec.md`**

Append to the "Refresh (TASK-003 D-02)" paragraph under `POST /auth/impersonation/exit`:

```markdown
A successful refresh of an impersonation family (grace replay included) writes `impersonation.request` (method, path) in the rotation transaction and returns `X-Impersonated-By`. If that write fails the response is `500` and the presented token stays usable. Refused refreshes write no such row and carry no header.
```

**Step 2: `specs/architect-architecture.md`**

Append at the end:

```markdown
### [TASK-001] Impersonation audit gaps: 01.07#5, 01.07#6

**Status:** implemented. Plan: `tasks/TASK-001/writing-plans-plan-epic01-07-audit.md`.

- **M-1. One header parser:** the audit middleware uses `get_authorization_scheme_param`, as `HTTPBearer` does. A second
  parser that is stricter than the authenticating one lets a request run without an audit row.
- **M-2. Refresh is audited in the service:** `POST /auth/refresh` has no access token, so the middleware cannot see it.
  The row is written in the rotation transaction (no row, no new tokens). The failure is a `500`, not `503 AUDIT_UNAVAILABLE`.
```

**Step 3: `specs/MANIFEST.md`**

Add under the other TASK-001 rule lines:

```markdown
- Impersonation audit gaps (TASK-001, M-1/M-2 in `architect-architecture.md`; implemented): the audit middleware and `HTTPBearer` share one header parser; a refresh of an impersonation session is audited in the rotation transaction
```

**Step 4: Verify**

Run:

```bash
uv run pytest
uv run ruff check .
uv run ruff format --check .
uv run mypy .
```

Expected: 1527 passed (1518 + 9); ruff and mypy clean.

**Step 5: Commit**

```bash
git add specs tasks/TASK-001/writing-plans-plan-epic01-07-audit.md
git commit -m "docs(tasks): record the 01.07#5 and 01.07#6 audit fixes (TASK-001)"
```

Run `/verify` before the code commits, as the repository's commit rule requires.
