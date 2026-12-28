# Epic-01 Remaining Gaps Implementation Plan

**Task:** TASK-001

> **For Claude:** Use `git-worktrees` to create isolated workspace, then implement with `coder` skill.

**Goal:** Close four Epic-01 gaps: deactivated trainers hidden in `/me/players` (US-01.12 #3), super_admin read of coach availability (US-01.10 #1), 20-way and 200-signup concurrency tests over HTTP, and OpenAPI examples plus complete error codes.

**Architecture:** One repository filter, one admin route over the existing `AvailabilityService`, one new e2e test module with a real connection pool, and a post-processor over the generated OpenAPI schema that derives common error codes from each route's dependency tree. No migration.

**Tech Stack:** FastAPI 0.168, SQLAlchemy 2.x async, Pydantic 2, pytest, testcontainers Postgres 16, httpx.

**Branch:** `feature/epic-01-gaps` is already merged (PR #22). Start a new branch from up-to-date `origin/development`, for example `feature/epic-01-remaining`.

**Not in scope:** NFR-001/NFR-004 load targets, DPO/product confirmations.

## Decisions and assumptions

| # | Decision | Reason |
|---|---|---|
| D1 | Filter in `PlayerRepository.links_for` (trainer `users.status = active`) | Every `links` array in `/me/players` comes from this query. Rows are not changed, so reactivation restores them. |
| D2 | `DELETE /me/players/{id}/trainers/{trainer_id}` still works for a hidden link | The criterion is about hiding; removing own data stays allowed. |
| D3 | New route `GET /admin/users/{user_id}/availability`, coaches only | `require_role` must not gain a super_admin bypass (TASK-002 R-01). The admin directory exposes user ids, not `coach_profiles.id`. |
| D4 | Other roles get `403` on the admin route | The spec says "any other caller => 404"; the repository convention (permission matrix) is 403 for a wrong role and 404 for a foreign tenant. Existing behaviour on the trainer route (other trainer => 404) is unchanged. Confirm with product if the literal wording is required. |
| D5 | Error codes common to a guard are derived from the dependency tree, not repeated per route | 71 routes; hand-written lists already miss 401/403/429 and leave FastAPI's `HTTPValidationError` shape on many 422s. |
| D6 | Examples live in one registry keyed by model class | A test validates each example against its model, so drift fails CI. |

Run every command from the worktree root. Before each `git commit` that changes `src/`, run `/verify` (project rule).

---

### Task 1: Hide deactivated trainers in `/me/players`

**Files:**
- Modify: `src/repositories/players.py` (`links_for`, imports)
- Test: `tests/e2e/test_me_players.py`

**Step 1: Write the failing test**

Append to the test functions of `tests/e2e/test_me_players.py`. Add any of these imports that the module lacks: `create_admin`, `create_player_profile`, `create_trainer`, `create_user`, `link_player` from `tests.helpers`; `FrozenClock` from `tests.fakes.clock`.

```python
async def test__me_players__deactivated_trainer_is_hidden_until_reactivated(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, clock: FrozenClock
) -> None:
    admin = await create_admin(db_session, hasher)
    hidden = await create_trainer(db_session, hasher)
    visible = await create_trainer(db_session, hasher, email="o@example.com", slug="o")
    parent = await create_user(db_session, hasher, email="parent@example.com")
    kid = await create_player_profile(db_session, parent, display_name="Kid", is_dependent=True)
    for trainer in (hidden, visible):
        await link_player(db_session, trainer, kid, linked_at=clock.now())
    hidden_id, visible_id = str(hidden.id), str(visible.id)
    admin_headers = bearer((await login(client, admin.email))["access_token"])
    parent_headers = bearer((await login(client, parent.email))["access_token"])
    status_url = f"/api/v1/admin/users/{hidden_id}"

    await client.post(f"{status_url}/deactivate", json={}, headers=admin_headers)
    listed = await client.get("/api/v1/me/players", headers=parent_headers)
    single = await client.get(f"/api/v1/me/players/{kid.id}", headers=parent_headers)
    await client.post(f"{status_url}/reactivate", json={}, headers=admin_headers)
    restored = await client.get(f"/api/v1/me/players/{kid.id}", headers=parent_headers)

    assert [link["trainer_id"] for link in listed.json()["items"][0]["links"]] == [visible_id]
    assert [link["trainer_id"] for link in single.json()["links"]] == [visible_id]
    assert {link["trainer_id"] for link in restored.json()["links"]} == {hidden_id, visible_id}
```

**Step 2: Run it**

Run: `uv run pytest tests/e2e/test_me_players.py -k deactivated_trainer -v`
Expected: FAIL, both ids are present after deactivation.

**Step 3: Implement**

In `src/repositories/players.py` add imports:

```python
from src.models.enums import LinkSource, LinkStatus, UserStatus
from src.models.identity import User
```

Replace the statement in `links_for`:

```python
    async def links_for(self, profile_ids: Sequence[UUID]) -> dict[UUID, list[LinkRow]]:
        """Links shown to the owner. A trainer who is not active is hidden, not deleted."""
        result = await self._session.execute(
            select(TrainerPlayerLink, TrainerProfile.business_name)
            .join(TrainerProfile, TrainerProfile.user_id == TrainerPlayerLink.trainer_id)
            .join(User, User.id == TrainerPlayerLink.trainer_id)
            .where(
                TrainerPlayerLink.player_profile_id.in_(profile_ids),
                User.status == UserStatus.ACTIVE,
            )
            .order_by(TrainerPlayerLink.linked_at, TrainerPlayerLink.id)
        )
```

The grouping loop below it stays as is. `add_trainer` also reads this query, but it holds a share lock on an active trainer row, so its `next(...)` lookup still finds the link.

**Step 4: Run**

Run: `uv run pytest tests/e2e/test_me_players.py tests/integration/test_player_service.py -q`
Expected: PASS. If an existing test creates a link to a non-active trainer and expects it in `links`, stop and report it.

**Step 5: Commit**

```bash
git add src/repositories/players.py tests/e2e/test_me_players.py
git commit -m "fix(players): hide deactivated trainers in /me/players (TASK-001 US-01.12)"
```

---

### Task 2: super_admin reads coach availability

**Files:**
- Modify: `src/services/availability.py`, `src/api/v1/admin/routes.py`
- Test: `tests/e2e/test_availability_routes.py`, `tests/e2e/test_permission_matrix.py`

**Step 1: Write the failing tests**

In `tests/e2e/test_availability_routes.py` add `create_admin` to the `tests.helpers` import and:

```python
async def test__availability__admin_reads_a_coach_week_and_nothing_else(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    trainer = await create_trainer(db_session, hasher)
    coach, _ = await create_coach(db_session, hasher, trainer)
    former, _ = await create_coach(
        db_session, hasher, trainer, email="former@example.com", is_active=False
    )
    player = await create_user(db_session, hasher, email="p@example.com")
    await create_player_profile(db_session, player)
    admin = await create_admin(db_session, hasher)
    await client.put(_ME, json={"windows": [_WINDOW]}, headers=await _headers(client, coach.email))
    admin_headers = await _headers(client, admin.email)

    seen = await client.get(f"/api/v1/admin/users/{coach.id}/availability", headers=admin_headers)
    hidden = [
        await client.get(f"/api/v1/admin/users/{user.id}/availability", headers=admin_headers)
        for user in (former, player, trainer)
    ]

    assert seen.status_code == HTTPStatus.OK
    assert len(seen.json()["windows"]) == 1
    assert [response.status_code for response in hidden] == [HTTPStatus.NOT_FOUND] * 3
```

In `tests/e2e/test_permission_matrix.py` add one row next to the other `_ADMIN` rows:

```python
    Row(HTTPMethod.GET, f"{_ADMIN}/availability", _NO, _NO, _NO, _NO, _GONE),
```

**Step 2: Run**

Run: `uv run pytest tests/e2e/test_availability_routes.py tests/e2e/test_permission_matrix.py -q`
Expected: FAIL (route does not exist).

**Step 3: Implement**

`src/services/availability.py`, after `get_for_trainer_coach`:

```python
    async def get_coach_week(self, user_id: UUID) -> Week:
        """Cross-tenant on purpose (FR-041): the calling route must require a super_admin."""
        async with self._uow.begin():
            if await self._coaches.get_active_by_user(user_id) is None:
                raise _not_found()
            subject = Subject(AvailabilitySubject.COACH, user_id, await self._timezone(user_id))
            return await self._read(subject)
```

`src/api/v1/admin/routes.py`, add imports:

```python
from src.api.providers import (
    get_admin_service,
    get_availability_service,
    get_impersonation_service,
)
from src.api.v1.common.availability import AvailabilityResponse, to_availability_response
from src.services.availability import AvailabilityService
```

Add after `get_user`:

```python
@router.get(
    "/users/{user_id}/availability",
    response_model=AvailabilityResponse,
    summary="Availability of a coach",
    operation_id="admin_coach_availability",
    responses=error_responses(*_COMMON_ERRORS, ErrorCode.NOT_FOUND),
)
async def coach_availability(
    user_id: UUID,
    _: _AdminDep,
    service: Annotated[AvailabilityService, Depends(get_availability_service)],
) -> AvailabilityResponse:
    return to_availability_response(await service.get_coach_week(user_id))
```

**Step 4: Run**

Run: `uv run pytest tests/e2e/test_availability_routes.py tests/e2e/test_permission_matrix.py tests/unit/test_route_guards.py -q`
Expected: PASS.

**Step 5: Commit**

```bash
git add src/services/availability.py src/api/v1/admin/routes.py tests/e2e
git commit -m "feat(admin): let super_admin read coach availability (TASK-001 US-01.10)"
```

---

### Task 3: 20-way and 200-signup concurrency tests over HTTP

The existing tests in `tests/integration/test_registration_races.py` cap in-flight calls at 10 (`Semaphore(_PARALLEL)`) and call the service, so they prove neither "20 parallel => 19 x 404" nor "200 concurrent". Keep them; add an e2e module.

The shared e2e `client` fixture cannot be used: it borrows one savepoint session. This module needs committed transactions and its own pool. `REGISTER_PER_IP` allows 10 per minute, so each request uses its own client IP.

**Files:**
- Create: `tests/e2e/test_register_concurrency.py`

**Step 1: Write the tests**

```python
"""Share-link sign-up under real parallelism: HTTP in, committed transactions underneath."""

from asyncio import create_task, gather, sleep, wait_for
from collections import Counter
from collections.abc import AsyncIterator
from datetime import timedelta
from http import HTTPStatus

from fakeredis import FakeAsyncRedis
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response
from pytest import fixture, mark
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine

from src.api.state import AppState
from src.core.config import Settings
from src.core.errors import ErrorCode
from src.core.security import AccessTokenCodec, PasswordHasher
from src.db.session import create_session_factory
from src.main import create_app
from src.models.enums import ShareLinkKind
from src.models.profiles import ShareLink, TrainerPlayerLink
from tests.conftest import START, STRONG_PASSWORD
from tests.fakes.camps import FakeCampSubmissionReader
from tests.fakes.clock import FrozenClock
from tests.fakes.purchases import FakePurchaseGateway
from tests.fakes.queue import InMemoryJobQueue
from tests.fakes.rsvp import FakeRsvpGateway
from tests.fakes.storage import InMemoryObjectStorage
from tests.helpers import create_share_link, create_trainer

pytestmark = mark.integration

_COACH_PARALLEL = 20
_STATIC_PARALLEL = 200
_POOL_SIZE = 20  # equals _COACH_PARALLEL; stays well below Postgres max_connections
_POOL_TIMEOUT_SECONDS = 60
_WAIT_TIMEOUT_SECONDS = 30
_POLL_SECONDS = 0.05
_INVITEE = "invitee@example.com"
_LOCK_WAITERS = text(
    "SELECT count(*) FROM pg_stat_activity "
    "WHERE datname = current_database() AND wait_event_type = 'Lock'"
)


@fixture
async def pooled_engine(
    postgres_url: str, migrated_engine: AsyncEngine, clean_committed_data: None
) -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(
        postgres_url,
        pool_size=_POOL_SIZE,
        max_overflow=0,
        pool_timeout=_POOL_TIMEOUT_SECONDS,
    )
    yield engine
    await engine.dispose()


@fixture
def app(
    pooled_engine: AsyncEngine,
    settings: Settings,
    clock: FrozenClock,
    hasher: PasswordHasher,
    codec: AccessTokenCodec,
    redis: FakeAsyncRedis,
    object_storage: InMemoryObjectStorage,
    rsvp: FakeRsvpGateway,
    purchases: FakePurchaseGateway,
    camp_reader: FakeCampSubmissionReader,
) -> FastAPI:
    return create_app(
        AppState(
            settings=settings,
            session_factory=create_session_factory(pooled_engine),
            redis=redis,
            clock=clock,
            hasher=hasher,
            codec=codec,
            job_queue_factory=InMemoryJobQueue,
            object_storage=object_storage,
            rsvp=rsvp,
            purchases=purchases,
            camps=camp_reader,
        )
    )


async def test__register_concurrency__twenty_redemptions_of_a_coach_link_have_one_winner(
    app: FastAPI, migrated_engine: AsyncEngine, hasher: PasswordHasher
) -> None:
    link = await _committed_link(migrated_engine, hasher, ShareLinkKind.COACH_UNIQUE)

    async with AsyncSession(migrated_engine) as holder:
        async with holder.begin():
            # Holding the link row lines all requests up inside the database, then frees them.
            await holder.execute(
                select(ShareLink.id).where(ShareLink.id == link.id).with_for_update()
            )
            requests = [
                create_task(_register(app, number, link.code, _INVITEE))
                for number in range(_COACH_PARALLEL)
            ]
            await wait_for(
                _until_lock_waiters(migrated_engine, _COACH_PARALLEL), _WAIT_TIMEOUT_SECONDS
            )
        responses = await wait_for(gather(*requests), _WAIT_TIMEOUT_SECONDS)

    assert Counter(response.status_code for response in responses) == {
        HTTPStatus.CREATED: 1,
        HTTPStatus.NOT_FOUND: _COACH_PARALLEL - 1,
    }
    assert {
        response.json()["error_code"]
        for response in responses
        if response.status_code == HTTPStatus.NOT_FOUND
    } == {ErrorCode.SHARE_LINK_INVALID}


async def test__register_concurrency__200_signups_on_a_static_link_lose_no_writes(
    app: FastAPI, migrated_engine: AsyncEngine, hasher: PasswordHasher
) -> None:
    link = await _committed_link(migrated_engine, hasher, ShareLinkKind.PLAYER_STATIC)

    responses = await gather(
        *(
            _register(app, number, link.code, f"player{number}@example.com")
            for number in range(_STATIC_PARALLEL)
        )
    )

    assert Counter(response.status_code for response in responses) == {
        HTTPStatus.CREATED: _STATIC_PARALLEL
    }
    async with AsyncSession(migrated_engine) as session:
        links = await session.scalar(select(func.count()).select_from(TrainerPlayerLink))
        uses = await session.scalar(select(ShareLink.use_count).where(ShareLink.id == link.id))
    assert (links, uses) == (_STATIC_PARALLEL, _STATIC_PARALLEL)


async def _committed_link(
    engine: AsyncEngine, hasher: PasswordHasher, kind: ShareLinkKind
) -> ShareLink:
    coach = kind is ShareLinkKind.COACH_UNIQUE
    async with AsyncSession(engine, expire_on_commit=False) as session:
        trainer = await create_trainer(session, hasher)
        return await create_share_link(
            session,
            trainer,
            kind=kind,
            target_email=_INVITEE if coach else None,
            expires_at=START + timedelta(days=7) if coach else None,
        )


async def _register(app: FastAPI, number: int, code: str, email: str) -> Response:
    # A distinct client address per request keeps the per-IP sign-up limit out of the test.
    transport = ASGITransport(app=app, client=(f"10.0.{number // 250}.{number % 250 + 1}", 50000))
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.post(
            "/api/v1/auth/register",
            params={"share_code": code},
            json={
                "email": email,
                "password": STRONG_PASSWORD,
                "first_name": "Nina",
                "last_name": "Player",
                "timezone": "UTC",
            },
        )


async def _until_lock_waiters(engine: AsyncEngine, expected: int) -> None:
    while True:
        # A new connection block per poll: the statistics view is a per-transaction snapshot.
        async with engine.connect() as connection:
            if await connection.scalar(_LOCK_WAITERS) >= expected:
                return
        await sleep(_POLL_SECONDS)
```

**Step 2: Run**

Run: `uv run pytest tests/e2e/test_register_concurrency.py -v`
Expected: 2 PASS. These are tests of existing behaviour, so there is no red phase from production code.

**Step 3: Prove the barrier can fail**

Temporarily set `_POOL_SIZE = 10` and run the 20-way test. Expected: FAIL with `TimeoutError` (only 10 requests reach the lock). Restore `20`. Then run the module 5 times to check for flakiness:

Run: `for run in 1 2 3 4 5; do uv run pytest tests/e2e/test_register_concurrency.py -q || break; done`

If a test fails with the correct pool size, that is a product finding: use `/debugger`, do not relax the assertion.

**Step 4: Commit**

```bash
git add tests/e2e/test_register_concurrency.py
git commit -m "test(registration): prove 20-way and 200-signup concurrency over HTTP (TASK-001)"
```

---

### Task 4: Complete error codes in OpenAPI

**Files:**
- Create: `src/api/openapi.py`, `tests/unit/test_openapi_schema.py`
- Modify: `src/main.py`

**Step 1: Write the failing tests**

```python
"""The published schema: every error has the envelope, its codes and one example per code."""

from typing import Any

from pytest import MonkeyPatch, fixture, mark

from src.core.config import Settings
from src.main import create_app

_ERROR_REF = "#/components/schemas/ErrorResponse"


@fixture
def schema(settings: Settings, monkeypatch: MonkeyPatch) -> dict[str, Any]:
    monkeypatch.setattr("src.main.get_settings", lambda: settings)
    return create_app().openapi()


def test__openapi__every_error_response_has_the_envelope_and_an_example_per_code(
    schema: dict[str, Any],
) -> None:
    broken = []
    for path, method, status, response in _error_responses(schema):
        media = response["content"]["application/json"]
        codes = response["description"].split(", ")
        if media["schema"] != {"$ref": _ERROR_REF} or sorted(media.get("examples", {})) != codes:
            broken.append((path, method, status))

    assert broken == []


@mark.parametrize(
    ("method", "path", "status", "code"),
    [
        ("get", "/api/v1/me/players/{player_id}", "401", "UNAUTHENTICATED"),
        ("get", "/api/v1/me/players/{player_id}", "401", "IMPERSONATION_EXPIRED"),
        ("get", "/api/v1/me/players/{player_id}", "403", "FORBIDDEN"),
        ("get", "/api/v1/me/players/{player_id}", "403", "PASSWORD_CHANGE_REQUIRED"),
        ("get", "/api/v1/me/players/{player_id}", "422", "VALIDATION_ERROR"),
        ("get", "/api/v1/me/players/{player_id}", "429", "RATE_LIMITED"),
        ("get", "/api/v1/me/players/{player_id}", "503", "AUDIT_UNAVAILABLE"),
        ("get", "/api/v1/trainer/coaches", "404", "CONTEXT_NOT_LINKED"),
        ("get", "/api/v1/admin/users", "403", "IMPERSONATION_FORBIDDEN"),
        ("post", "/api/v1/auth/refresh", "429", "RATE_LIMITED"),
    ],
)
def test__openapi__guard_codes_are_listed(
    schema: dict[str, Any], method: str, path: str, status: str, code: str
) -> None:
    assert code in schema["paths"][path][method]["responses"][status]["description"].split(", ")


def test__openapi__framework_validation_shape_is_gone(schema: dict[str, Any]) -> None:
    assert "HTTPValidationError" not in schema["components"]["schemas"]
    assert "ValidationError" not in schema["components"]["schemas"]


def _error_responses(schema: dict[str, Any]) -> list[tuple[str, str, str, dict[str, Any]]]:
    return [
        (path, method, status, response)
        for path, operations in schema["paths"].items()
        for method, operation in operations.items()
        for status, response in operation["responses"].items()
        if int(status) >= 400
    ]
```

**Step 2: Run**

Run: `uv run pytest tests/unit/test_openapi_schema.py -v`
Expected: FAIL.

**Step 3: Implement `src/api/openapi.py`**

```python
"""Completes the generated schema with what the framework cannot know.

Error codes raised by guards are derived from each route's dependency tree, so a new route
documents them without repeating them in `responses=`.
"""

from collections.abc import Iterator
from http import HTTPStatus
from typing import Any

from fastapi import FastAPI
from fastapi.dependencies.models import Dependant
from fastapi.routing import iter_route_contexts

from src.api.deps import (
    forbid_impersonation,
    get_gated_principal,
    get_optional_principal,
    get_principal,
    ip_rate_limit,
    register_rate_limit,
    require_admin,
    require_tenant_scope,
)
from src.core.errors import ErrorCode, status_for

_ERROR_REF = "#/components/schemas/ErrorResponse"
_REF_PREFIX = "#/components/schemas/"
_EXAMPLE_REQUEST_ID = "3f2b9c0a8d1e4f6a9b7c5d2e1a0f4b8c"
_SIGNED_IN = (
    ErrorCode.UNAUTHENTICATED,
    ErrorCode.IMPERSONATION_EXPIRED,
    ErrorCode.RATE_LIMITED,
    ErrorCode.AUDIT_UNAVAILABLE,  # impersonated requests are fail-closed on the audit row
)
_GUARD_CODES: dict[object, tuple[ErrorCode, ...]] = {
    get_principal: _SIGNED_IN,
    get_gated_principal: (ErrorCode.PASSWORD_CHANGE_REQUIRED,),
    get_optional_principal: (*_SIGNED_IN, ErrorCode.PASSWORD_CHANGE_REQUIRED),
    require_admin: (ErrorCode.FORBIDDEN, ErrorCode.IMPERSONATION_FORBIDDEN),
    require_tenant_scope: (ErrorCode.CONTEXT_NOT_LINKED,),
    forbid_impersonation: (ErrorCode.IMPERSONATION_FORBIDDEN,),
    ip_rate_limit: (ErrorCode.RATE_LIMITED,),
    register_rate_limit: (ErrorCode.RATE_LIMITED,),
}


def install_openapi(app: FastAPI) -> None:
    build_default = app.openapi

    def _build() -> dict[str, Any]:
        if app.openapi_schema is None:
            schema = build_default()  # caches the same dict on the app; mutated in place
            _complete_errors(app, schema)
        return app.openapi_schema or {}

    app.openapi = _build  # type: ignore[method-assign]


def _complete_errors(app: FastAPI, schema: dict[str, Any]) -> None:
    for context in iter_route_contexts(app.routes):
        operations = schema["paths"].get(context.path or "", {})
        guard_codes = _guard_codes(getattr(context, "dependant", None))
        for method in context.methods or set():
            operation = operations.get(method.lower())
            if operation is not None:
                _rewrite_errors(operation, guard_codes)
    for unused in ("HTTPValidationError", "ValidationError"):
        schema["components"]["schemas"].pop(unused, None)


def _rewrite_errors(operation: dict[str, Any], guard_codes: set[str]) -> None:
    codes = set(guard_codes)
    if "parameters" in operation or "requestBody" in operation:
        codes.add(ErrorCode.VALIDATION_ERROR.value)
    responses = operation["responses"]
    for status, response in list(responses.items()):
        if int(status) < HTTPStatus.BAD_REQUEST:
            continue
        media = response.get("content", {}).get("application/json", {})
        if media.get("schema") == {"$ref": _ERROR_REF}:
            codes.update(response["description"].split(", "))
        del responses[status]  # FastAPI's default 422 has another shape and is rebuilt
    grouped: dict[HTTPStatus, list[ErrorCode]] = {}
    for code in sorted(ErrorCode(name) for name in codes):
        status_value = status_for(code)
        if status_value is not None:
            grouped.setdefault(status_value, []).append(code)
    for status_value, names in sorted(grouped.items()):
        responses[str(status_value.value)] = _error_response(status_value, names)


def _error_response(status: HTTPStatus, codes: list[ErrorCode]) -> dict[str, Any]:
    return {
        "description": ", ".join(code.value for code in codes),
        "content": {
            "application/json": {
                "schema": {"$ref": _ERROR_REF},
                "examples": {code.value: {"value": _error_example(status, code)} for code in codes},
            }
        },
    }


def _error_example(status: HTTPStatus, code: ErrorCode) -> dict[str, Any]:
    return {
        "status_code": status.value,
        "error": status.phrase,
        "error_code": code.value,
        "message": f"{code.value.replace('_', ' ').capitalize()}.",
        "details": None,
        "request_id": _EXAMPLE_REQUEST_ID,
    }


def _guard_codes(dependant: Dependant | None) -> set[str]:
    codes: set[str] = set()
    for call in _dependency_calls(dependant):
        codes.update(code.value for code in _GUARD_CODES.get(call, ()))
        # `require_role` returns a new closure per route, so it is matched by name.
        if getattr(call, "__qualname__", "").startswith("require_role."):
            codes.add(ErrorCode.FORBIDDEN.value)
    return codes


def _dependency_calls(dependant: Dependant | None) -> Iterator[object]:
    for child in dependant.dependencies if dependant else []:
        yield child.call
        yield from _dependency_calls(child)
```

`_REF_PREFIX` is used in Task 5; drop it here if ruff complains and add it back there.

In `src/main.py` import `from src.api.openapi import install_openapi` and call `install_openapi(app)` after the routers are included, just before `create_app` returns.

**Step 4: Run**

Run: `uv run pytest tests/unit/test_openapi_schema.py tests/e2e/test_openapi_error_codes.py tests/e2e/test_admin_erasure.py tests/e2e/test_auth_session_routes.py tests/unit/test_route_guards.py -q`
Expected: PASS. If a route with no parameters and no body lists no error at all, that is correct.

**Step 5: Spot-check routes whose codes are raised by services**

The post-processor cannot see service-raised codes. Run `grep -rn "ErrorCode\." src/services` and compare with the `responses=` list of each calling route. Add any missing code to that route's `error_responses(...)`.

**Step 6: Commit**

```bash
git add src/api/openapi.py src/main.py tests/unit/test_openapi_schema.py src/api/v1
git commit -m "feat(api): document guard error codes with examples in OpenAPI (TASK-001)"
```

---

### Task 5: Request and success-response examples

**Files:**
- Create: `src/api/openapi_examples.py`
- Modify: `src/api/openapi.py`
- Test: `tests/unit/test_openapi_schema.py`

**Step 1: Write the failing tests**

Add to `tests/unit/test_openapi_schema.py` (imports: `from pydantic import BaseModel`, `from src.api.openapi_examples import EXAMPLES`):

```python
def test__openapi__every_json_body_has_an_example(schema: dict[str, Any]) -> None:
    components = schema["components"]["schemas"]
    missing = set()
    for operations in schema["paths"].values():
        for operation in operations.values():
            bodies = [operation.get("requestBody", {})] + [
                response
                for status, response in operation["responses"].items()
                if int(status) < 400
            ]
            for body in bodies:
                media = body.get("content", {}).get("application/json", {})
                for name in _referenced(media.get("schema", {})):
                    if "examples" not in components[name]:
                        missing.add(name)

    assert missing == set()


@mark.parametrize("model", list(EXAMPLES), ids=lambda model: model.__name__)
def test__openapi__example_matches_its_model(model: type[BaseModel]) -> None:
    model.model_validate(EXAMPLES[model])


def _referenced(node: dict[str, Any]) -> list[str]:
    """Component names of a body schema, including the members of a union or nullable body."""
    if "$ref" in node:
        return [node["$ref"].rsplit("/", 1)[-1]]
    return [name for member in node.get("anyOf", []) for name in _referenced(member)]
```

**Step 2: Run**

Run: `uv run pytest tests/unit/test_openapi_schema.py -q`
Expected: FAIL with ImportError.

**Step 3: Create `src/api/openapi_examples.py`**

All values are synthetic.

```python
"""One example per request and response body. A unit test validates each against its model."""

from typing import Any

from pydantic import BaseModel

from src.api.v1.admin import schemas as admin
from src.api.v1.auth import schemas as auth
from src.api.v1.common import availability, schemas as common
from src.api.v1.me import approval_schemas, coach_schemas, player_schemas, schemas as me
from src.api.v1.public import schemas as public
from src.api.v1.trainer import branding_schemas, share_link_schemas
from src.api.v1.trainer.coach_schemas import CoachSummary

_ID = "0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5b"
_TRAINER_ID = "0190a1b2-0000-7000-8000-000000000001"
_AT = "2026-12-14T12:00:00Z"
_EMAIL = "user@example.com"
_PASSWORD = "example-passphrase-only"  # noqa: S105
_TOKEN = "example-opaque-token-0000000000"  # noqa: S105
_UPLOAD_KEY = "uploads/example-object"

_USER_BRIEF = {
    "id": _ID,
    "email": _EMAIL,
    "role": "player",
    "status": "active",
    "email_verified": True,
    "must_change_password": False,
}
_TOKEN_PAIR = {
    "access_token": _TOKEN,
    "refresh_token": _TOKEN,
    "token_type": "bearer",
    "expires_in": 900,
    "trainer_id": _TRAINER_ID,
}
_WINDOW = {"weekday": 0, "start_time": "16:00", "end_time": "18:00", "is_available": True}
_LINK = {
    "trainer_id": _TRAINER_ID,
    "business_name": "Acme Tennis",
    "status": "active",
    "linked_at": _AT,
    "source": "parent",
}
_PLAYER = {
    "id": _ID,
    "display_name": "Alex Doe",
    "birth_date": "2016-06-01",
    "gender": "female",
    "school": None,
    "jersey_number": 7,
    "skill_level": None,
    "is_dependent": True,
    "has_login": False,
    "token_spend_requires_approval": True,
    "emergency_contact": None,
    "links": [_LINK],
}
_APPROVAL = {
    "id": _ID,
    "player_profile_id": _ID,
    "trainer_id": _TRAINER_ID,
    "subject_type": "event",
    "subject_id": _ID,
    "amount_cents": 1500,
    "currency": "USD",
    "token_amount": None,
    "status": "pending",
    "requested_at": _AT,
    "expires_at": "2026-12-16T12:00:00Z",
    "responded_at": None,
    "parent_note": None,
}
_COACH_SUMMARY = {
    "id": _ID,
    "user_id": _ID,
    "display_name": "Sam Coach",
    "is_active": True,
    "is_public": True,
    "joined_at": _AT,
}
_SHARE_LINK = {
    "id": _ID,
    "code": "example-share-code",
    "kind": "player_static",
    "target_email": None,
    "expires_at": None,
    "max_uses": None,
    "use_count": 3,
    "is_active": True,
    "created_at": _AT,
}
_ADMIN_USER = {
    "id": _ID,
    "email": _EMAIL,
    "role": "coach",
    "status": "active",
    "first_name": "Sam",
    "last_name": "Coach",
    "created_at": _AT,
    "last_login_at": _AT,
}
_BRANDING = {
    "business_name": "Acme Tennis",
    "logo_url": None,
    "primary_colour": "#0055AA",
    "secondary_colour": "#FFFFFF",
}
_PROFILE = {
    "first_name": "Nina",
    "last_name": "Player",
    "phone": None,
    "school": None,
    "timezone": "Europe/Minsk",
    "avatar_url": None,
}
_UPLOAD_REQUEST = {"content_type": "image/png", "size_bytes": 204800}
_REASON = {"reason": "support ticket 4711"}

EXAMPLES: dict[type[BaseModel], dict[str, Any]] = {
    # auth
    auth.LoginRequest: {"identifier": _EMAIL, "password": _PASSWORD},
    auth.RegisterRequest: {
        "email": _EMAIL,
        "password": _PASSWORD,
        "first_name": "Nina",
        "last_name": "Player",
        "timezone": "Europe/Minsk",
    },
    auth.RefreshRequest: {"refresh_token": _TOKEN},
    auth.LogoutRequest: {"refresh_token": _TOKEN},
    auth.SwitchContextRequest: {"trainer_id": _TRAINER_ID, "refresh_token": _TOKEN},
    auth.PasswordResetRequest: {"email": _EMAIL},
    auth.PasswordResetConfirm: {"token": _TOKEN, "new_password": _PASSWORD},
    auth.VerifyEmailRequest: {"token": _TOKEN},
    auth.EmailChangeConfirm: {"token": _TOKEN},
    auth.SetupRequest: {"token": _TOKEN, "new_password": _PASSWORD},
    auth.AcceptedResponse: {"status": "accepted"},
    auth.TokenPair: _TOKEN_PAIR,
    auth.AuthResponse: {**_TOKEN_PAIR, "user": _USER_BRIEF},
    auth.RegistrationResult: {
        "trainer_id": _TRAINER_ID,
        "linked_player_profile_ids": [_ID],
        "already_linked": False,
    },
    # common
    common.ConfirmUploadRequest: {"object_key": _UPLOAD_KEY},
    common.UploadUrlResponse: {
        "upload_url": "https://storage.example.com/upload",
        "object_key": _UPLOAD_KEY,
        "required_headers": {"Content-Type": "image/png"},
        "expires_at": _AT,
    },
    availability.ReplaceAvailabilityRequest: {"windows": [_WINDOW]},
    availability.AvailabilityResponse: {
        "timezone": "Europe/Minsk",
        "windows": [{"id": _ID, **_WINDOW}],
    },
    # me
    me.UpdateMe: {"first_name": "Nina", "timezone": "Europe/Minsk"},
    me.ChangePasswordRequest: {"current_password": _PASSWORD, "new_password": _PASSWORD},
    me.EmailChangeRequest: {"new_email": "new@example.com", "current_password": _PASSWORD},
    me.UploadUrlRequest: _UPLOAD_REQUEST,
    me.MeResponse: {
        "user": _USER_BRIEF,
        "profile": _PROFILE,
        "trainer_id": _TRAINER_ID,
        "impersonated_by": None,
    },
    me.ContextsResponse: {
        "items": [
            {
                "trainer_id": _TRAINER_ID,
                "business_name": "Acme Tennis",
                "slug": "acme",
                "logo_url": None,
                "is_current": True,
                "linked_player_profile_ids": [_ID],
            }
        ]
    },
    coach_schemas.UpdateCoachProfile: {"bio": "Junior coach", "is_public": True},
    coach_schemas.CoachProfileResponse: {
        "id": _ID,
        "trainer_id": _TRAINER_ID,
        "bio": "Junior coach",
        "credentials": None,
        "certifications": [{"name": "Level 1", "issuer": None, "year": 2024}],
        "is_public": True,
        "is_active": True,
        "joined_at": _AT,
    },
    player_schemas.CreateDependent: {
        "display_name": "Alex Doe",
        "birth_date": "2016-06-01",
        "gender": "female",
        "trainer_ids": [_TRAINER_ID],
    },
    player_schemas.UpdateDependent: {"jersey_number": 7},
    player_schemas.AddTrainerLinkRequest: {"trainer_id": _TRAINER_ID},
    player_schemas.CreateChildLogin: {"username": "alex.doe", "password": _PASSWORD},
    player_schemas.ChildLoginResponse: {
        "player_profile_id": _ID,
        "user_id": _ID,
        "username": "alex.doe",
    },
    player_schemas.TrainerLinkOut: _LINK,
    player_schemas.PlayerProfileResponse: _PLAYER,
    common.CursorPage[player_schemas.PlayerProfileResponse]: {
        "items": [_PLAYER],
        "next_cursor": None,
    },
    approval_schemas.DenyApprovalRequest: {"parent_note": "Not this week"},
    approval_schemas.ApprovalResponse: _APPROVAL,
    common.CursorPage[approval_schemas.ApprovalResponse]: {
        "items": [_APPROVAL],
        "next_cursor": None,
    },
    # trainer
    share_link_schemas.CreateShareLink: {"kind": "player_static"},
    share_link_schemas.ShareLinkResponse: _SHARE_LINK,
    common.CursorPage[share_link_schemas.ShareLinkResponse]: {
        "items": [_SHARE_LINK],
        "next_cursor": None,
    },
    CoachSummary: _COACH_SUMMARY,
    common.CursorPage[CoachSummary]: {"items": [_COACH_SUMMARY], "next_cursor": None},
    branding_schemas.UpdateBranding: {"primary_colour": "#0055AA"},
    branding_schemas.LogoUploadRequest: _UPLOAD_REQUEST,
    branding_schemas.BrandingResponse: {
        **_BRANDING,
        "slug": "acme",
        "address": None,
        "website": "https://acme.example.com",
        "description": None,
    },
    # public
    public.PublicBranding: _BRANDING,
    public.ShareLinkPreview: {
        "trainer_business_name": "Acme Tennis",
        "trainer_slug": "acme",
        "logo_url": None,
        "kind": "player_static",
        "is_valid": True,
    },
    public.PublicCoach: {
        "id": _ID,
        "display_name": "Sam Coach",
        "bio": None,
        "credentials": None,
        "certifications": [],
        "trainer_business_name": "Acme Tennis",
    },
    # admin
    admin.ImpersonateRequest: _REASON,
    admin.ImpersonationResponse: {
        **_TOKEN_PAIR,
        "session_id": _ID,
        "expires_at": _AT,
        "target_user_id": _ID,
    },
    admin.AdminUpdateUser: {"email_verified": True},
    admin.ProvisionTrainer: {
        "email": _EMAIL,
        "first_name": "Toni",
        "last_name": "Trainer",
        "business_name": "Acme Tennis",
        "slug": "acme",
    },
    admin.ProvisionTrainerResponse: {
        "id": _TRAINER_ID,
        "email": _EMAIL,
        "business_name": "Acme Tennis",
        "slug": "acme",
        "status": "pending",
    },
    admin.StatusChangeRequest: _REASON,
    admin.EraseRequest: _REASON,
    admin.ErasureResponse: {
        "user_id": _ID,
        "erased_at": _AT,
        "legal_retention_until": "2033-12-14",
        "erased_dependent_count": 0,
    },
    admin.AdminUserDetail: {
        **_ADMIN_USER,
        "phone": None,
        "timezone": "UTC",
        "email_verified": True,
        "must_change_password": False,
        "deleted_at": None,
        "trainer_profile": None,
        "coach_profile": {"trainer_id": _TRAINER_ID, "is_active": True},
    },
    common.CursorPage[admin.AdminUserSummary]: {"items": [_ADMIN_USER], "next_cursor": None},
}
```

**Step 4: Inject them in `src/api/openapi.py`**

Add `from re import sub`, `from src.api.openapi_examples import EXAMPLES`, call `_add_examples(schema)` after `_complete_errors(app, schema)`, delete the unused `_REF_PREFIX` constant, and add at the bottom:

```python
def _add_examples(schema: dict[str, Any]) -> None:
    components = schema["components"]["schemas"]
    for model, example in EXAMPLES.items():
        # FastAPI's component name of a generic: `CursorPage[X]` -> `CursorPage_X_`.
        name = sub(r"[^a-zA-Z0-9.\-_]", "_", model.__name__)
        if name in components:
            components[name]["examples"] = [example]
```

**Step 5: Run**

Run: `uv run pytest tests/unit/test_openapi_schema.py -q`
Expected: PASS. A name in `missing` means a body model has no entry: add it.

**Step 6: Commit**

```bash
git add src/api/openapi.py src/api/openapi_examples.py tests/unit/test_openapi_schema.py
git commit -m "feat(api): add request and response examples to OpenAPI (TASK-001)"
```

---

### Task 6: Specs and final gates

**Files:**
- Modify: `specs/api-designer-spec.md`

**Step 1:** Read `specs/MANIFEST.md`, then in `specs/api-designer-spec.md`:
- add `GET /admin/users/{user_id}/availability` (super_admin; 200 `AvailabilityResponse`; 401, 403, 404) next to the trainer availability section and in the route table near the end;
- note on `PlayerProfileResponse.links` that links to non-active trainers are omitted;
- note that guard error codes and examples are generated by `src/api/openapi.py` and `src/api/openapi_examples.py`.

**Step 2:** Run the full gates and record real output:

```bash
uv run pytest -q
uv run ruff check .
uv run ruff format --check .
uv run mypy .
```

Expected: all pass. The baseline before this plan was 1260 passing tests.

**Step 3:** Commit.

```bash
git add specs/api-designer-spec.md
git commit -m "docs(spec): record the Epic-01 remaining-gap changes (TASK-001)"
```

## Open items to report, not fix

- D4: literal "any other caller => 404" versus the 403 role convention.
- Other player-facing reads that carry a `trainer_id` (for example `/me/approvals` history) are not filtered for deactivated trainers. They carry no trainer name. Confirm that history should stay visible.
