# Epic-01 Final Eight Criteria Implementation Plan

**Task:** TASK-001

> **For Claude:** Use `git-worktrees` to create isolated workspace, then implement with `coder` skill.

**Goal:** Close the 8 partial Epic-01 acceptance criteria (78/86 to 86/86), following the source spec literally.

**Architecture:** Existing layering (routes, services, repositories, models). Auth and route-guard fixes in `src/api`, two transaction-boundary fixes in the unlink and local-commerce paths, child erasure in `ErasureService`, and one new read-only `content_items` resource.

**Tech Stack:** Python 3.14, FastAPI, SQLAlchemy 2.1 async, Alembic, pytest + testcontainers (Postgres 16; Docker required).

**Source spec:** `/home/r_zubok/work/courses/python-accelerator/Task/Epics/Epic-01_User_Management_Authentication_SPEC.md`, section 9 (`01.05#4` = 4th checkbox of US-01.05).

**Working directory:** `/home/r_zubok/work/courses/inno-user-management-service/.worktrees/epic-01-partials` (branch `feature/epic-01-partials`). All paths below are relative to it.

**Rules for every task:** write the test, run it, see the stated failure, then implement. Run `/verify` right before each `git commit`.

---

## Coverage

| Criterion | Task |
|:---|:---|
| 01.12#1 status re-read per request | 1 |
| 01.07#5 every `act` request audited | 2 |
| 01.07#7 403 on every `/admin/*` | 3 |
| 01.10#1 coach availability 404 | 4 |
| 01.05#4 booking and `approved` in one transaction | 5 |
| 01.04#3 re-check under the link lock | 6 |
| 01.13#1 erase a child login | 7 |
| 01.06#3 child reads content | 8 |
| Specs, full verification | 9 |

## Decisions and risks (read before coding)

| # | Decision | Risk / alternative |
|:--|:---|:---|
| D1 | Only `status` is read from Postgres per request; the rest stays in the Redis principal cache | One extra primary-key lookup per authenticated request |
| D2 | The long-expired audit cut-off is removed | Anyone holding an old impersonation token can grow the append-only `audit_log` without a rate limit. Accepted because the spec says "every request"; raise it in the PR |
| D3 | Every refusal on trainer coach availability is 404, including anonymous and expired token | A client gets no 401 to trigger a token refresh on this one route |
| D4 | The local adapter joins the caller's transaction inside a savepoint; external adapters keep the "own session" rule | If the 5 s gateway timeout cancels a query on the shared connection, the request fails with 5xx instead of 503. The transaction rolls back, so nothing is booked and a retry is safe |
| D5 | The commitment check runs twice: without locks (fast refusal), then under the link lock | A remote Epic-02 gateway would hold the lock for up to 3 s, and each unlink uses a second pooled connection. Pool exhaustion ends as 503 |
| D6 | Erasing a child login also anonymises the dependent profile it signs in to | The parent loses that dependent from their list, irreversibly. TASK-003 M5 left this for the DPO: **get DPO confirmation before merge** |
| D7 | Content is `id, trainer_id, title, body`; `GET /api/v1/content`; no write API | Rows can only be seeded directly. Epic-04 owns authoring and will extend the table |

---

### Task 1: Re-read user status on every request (01.12#1)

**Files:**
- Modify: `src/repositories/users.py`, `src/api/deps.py` (`get_principal`)
- Test: `tests/e2e/test_principal_deps.py`

**Step 1: Write the failing test**

```python
async def test__principal__status_change_is_seen_despite_a_warm_cache(
    probe: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, codec: AccessTokenCodec
) -> None:
    user = await create_user(db_session, hasher, role=Role.PLAYER)
    headers = bearer(await _token(codec, user.id, Role.PLAYER))
    warm = await probe.get("/probe/gated", headers=headers)
    async with db_session.begin():
        # Direct write: no cache invalidation happens.
        await db_session.execute(
            update(User).where(User.id == user.id).values(status=UserStatus.INACTIVE)
        )

    after = await probe.get("/probe/gated", headers=headers)

    assert (warm.status_code, after.status_code) == (HTTPStatus.OK, HTTPStatus.UNAUTHORIZED)
```

Add `from src.models.identity import User` if missing.

**Step 2:** `uv run pytest tests/e2e/test_principal_deps.py -k warm_cache` — FAIL, `after` is 200.

**Step 3: Implement**

`src/repositories/users.py`, in `UserRepository`:

```python
    async def get_status(self, user_id: UUID) -> UserStatus | None:
        result = await self._session.execute(select(User.status).where(User.id == user_id))
        return result.scalar_one_or_none()
```

Import `UserStatus` from `src.models.enums` if missing.

`src/api/deps.py`, in `get_principal`, replace the `user_state = ...` block:

```python
    # Never cached (01.12#1): a deactivation must bite even if cache invalidation was lost.
    async with session.begin():
        status = await UserRepository(session).get_status(claims.user_id)
    if status is not UserStatus.ACTIVE:
        raise _unauthenticated()
    user_state = await _load_state(state, session, claims.user_id, claims.trainer_id)
    if user_state is None or user_state.role is not claims.role:
        raise _unauthenticated()
```

**Step 4:** `uv run pytest tests/e2e/test_principal_deps.py tests/e2e/test_admin_status.py` — PASS.

**Step 5:** `git commit -m "fix(auth): read user status from the database on each request (TASK-001 US-01.12)"`

---

### Task 2: Audit every request carrying `act` (01.07#5)

**Files:**
- Modify: `src/api/impersonation.py` (`_impersonation_claims`)
- Test: `tests/e2e/test_impersonation_routes.py:254`

**Step 1:** Replace `test__impersonate__long_expired_token_is_not_audited`:

```python
async def test__impersonate__long_expired_token_is_still_audited(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, clock: FrozenClock
) -> None:
    await create_admin(db_session, hasher)
    target = await create_user(db_session, hasher, email="player@example.com")
    started = await client.post(
        _IMPERSONATE.format(user_id=target.id), json=_REASON, headers=await _admin_headers(client)
    )

    clock.advance(timedelta(days=30))
    response = await client.get("/api/v1/me", headers=bearer(started.json()["access_token"]))

    rows = await audit_rows(db_session, "impersonation.request")
    assert response.status_code == HTTPStatus.UNAUTHORIZED
    assert response.headers["X-Impersonated-By"]
    assert [row.metadata_ for row in rows] == [{"method": "GET", "path": "/api/v1/me"}]
```

Import `audit_rows` from `tests.helpers`.

**Step 2:** `uv run pytest tests/e2e/test_impersonation_routes.py -k long_expired` — FAIL, no header.

**Step 3:** In `_impersonation_claims`, replace the `except ExpiredTokenError` branch:

```python
    except ExpiredTokenError as expired:
        claims = expired.claims  # signature verified; audited whatever its age (01.07#5)
```

**Step 4:** `uv run pytest tests/e2e/test_impersonation_routes.py tests/e2e/test_impersonation_audit.py` — PASS (the forged-token test still writes no row).

**Step 5:** `git commit -m "fix(impersonation): audit requests with expired act tokens (TASK-001 US-01.07)"`

---

### Task 3: 403 on every admin route while impersonating (01.07#7)

Two causes: `HiddenRoute` turns the 403 into 404, and a target with `must_change_password` is refused by the password gate before `act` is looked at.

**Files:**
- Modify: `src/api/deps.py` (`require_admin`), `src/api/hidden.py`, `src/api/openapi.py`
- Test: `tests/e2e/test_impersonation_routes.py`

**Step 1: Write the failing test**

```python
@mark.parametrize("must_change_password", [False, True])
async def test__impersonate__every_admin_route_is_403(
    must_change_password: bool,
    client: AsyncClient,
    app_state: AppState,
    db_session: AsyncSession,
    hasher: PasswordHasher,
) -> None:
    await create_admin(db_session, hasher)
    target = await create_user(
        db_session,
        hasher,
        email="player@example.com",
        must_change_password=must_change_password,
    )
    started = await client.post(
        _IMPERSONATE.format(user_id=target.id), json=_REASON, headers=await _admin_headers(client)
    )
    headers = bearer(started.json()["access_token"])
    routes = [
        route
        for route in app_routes(create_app(app_state))
        if route.path.startswith("/api/v1/admin/")
    ]

    answers = {}
    for route in routes:
        path = route.path.replace("{user_id}", str(target.id))
        response = await client.request(route.method, path, headers=headers, json={})
        answers[f"{route.method} {route.path}"] = (
            response.status_code,
            response.json()["error_code"],
        )

    expected = (HTTPStatus.FORBIDDEN, ErrorCode.IMPERSONATION_FORBIDDEN)
    assert answers == dict.fromkeys(answers, expected)
    assert len(answers) == len(routes) > 0
```

Imports: `from src.api.state import AppState`, `from src.main import create_app`, `app_routes` from `tests.helpers`.

**Step 2:** `uv run pytest tests/e2e/test_impersonation_routes.py -k every_admin_route` — FAIL (coach availability 404; `PASSWORD_CHANGE_REQUIRED` in the second case).

**Step 3: Implement**

`src/api/deps.py`, replace `require_admin`:

```python
async def forbid_impersonated_admin(
    principal: Annotated[Principal, Depends(get_principal)],
) -> None:
    """Runs before the password gate, so an impersonated caller always gets the same 403."""
    if principal.act is not None:
        raise DomainError(ErrorCode.IMPERSONATION_FORBIDDEN, "Not available while impersonating.")


async def require_admin(
    _: Annotated[None, Depends(forbid_impersonated_admin)],
    principal: Annotated[Principal, Depends(get_gated_principal)],
) -> Principal:
    """An impersonated token never has role super_admin (TASK-003 D-03)."""
    if principal.role is not Role.SUPER_ADMIN:
        raise DomainError(ErrorCode.FORBIDDEN, "Operation not permitted.")
    return principal
```

`src/api/hidden.py`: change the module docstring to "every refused caller gets 404, except an impersonated one, who gets 403 (01.07#7)" and the condition to:

```python
                if exc.status in _REFUSALS and exc.code is not ErrorCode.IMPERSONATION_FORBIDDEN:
```

`src/api/openapi.py`:
- import `forbid_impersonated_admin`; add `forbid_impersonated_admin: (ErrorCode.IMPERSONATION_FORBIDDEN,),` to `GUARD_CODES`;
- in `_rewrite_errors`, make the hidden filter keep that code:

```python
        codes = {
            code
            for code in codes
            if code == ErrorCode.IMPERSONATION_FORBIDDEN.value
            or status_for(ErrorCode(code)) not in (HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN)
        }
```

**Step 4:** `uv run pytest tests/e2e/test_impersonation_routes.py tests/e2e/test_permission_matrix.py tests/unit/test_route_guards.py tests/unit/test_openapi_schema.py` — PASS.

**Step 5:** `git commit -m "fix(admin): answer 403 to impersonated callers on every admin route (TASK-001 US-01.07)"`

---

### Task 4: Trainer coach availability is 404 to every refused caller (01.10#1)

**Files:**
- Modify: `src/api/v1/trainer/routes.py`, `src/api/openapi.py` (`_HIDDEN_OPERATIONS`)
- Test: `tests/e2e/test_permission_matrix.py`

**Step 1:** Replace the `/trainer/coaches/{_MISSING}/availability` row:

```python
    Row(
        HTTPMethod.GET,
        f"/trainer/coaches/{_MISSING}/availability",
        _GONE,
        _GONE,
        _GONE,
        _GONE,
        _GONE,
        anonymous=_GONE,
    ),
```

**Step 2:** `uv run pytest tests/e2e/test_permission_matrix.py -k "coaches and availability"` — FAIL with 403 and 401.

**Step 3: Implement** in `src/api/v1/trainer/routes.py`. Import `HiddenRoute` from `src.api.hidden`, add after the `router` definition:

```python
_hidden = APIRouter(route_class=HiddenRoute)  # 01.10#1
```

Change the coach availability route:

```python
@_hidden.get(
    "/coaches/{coach_id}/availability",
    response_model=AvailabilityResponse,
    summary="Availability of one of my coaches",
    operation_id="trainer_coach_availability",
    responses=error_responses(ErrorCode.NOT_FOUND),
)
async def coach_availability(
    coach_id: UUID, scope: _ScopeDep, service: _AvailabilityDep
) -> AvailabilityResponse:
    return to_availability_response(await service.get_for_trainer_coach(scope.trainer_id, coach_id))


router.include_router(_hidden)  # after the route; inherits the trainer guards
```

In `src/api/openapi.py`:

```python
_HIDDEN_OPERATIONS = frozenset({"admin_coach_availability", "trainer_coach_availability"})
```

**Step 4:** `uv run pytest tests/e2e/test_permission_matrix.py tests/e2e/test_tenant_isolation.py tests/e2e/test_availability_routes.py tests/unit/test_route_guards.py tests/unit/test_openapi_schema.py` — PASS.

**Step 5:** `git commit -m "fix(trainer): hide coach availability from refused callers (TASK-001 US-01.10)"`

---

### Task 5: Booking and approval commit together (01.05#4)

**Files:**
- Modify: `src/integrations/local_commerce.py`, `src/services/factory.py`, `src/core/ports.py` (`PurchaseGateway` docstring), `src/services/rsvps.py` (`_book` docstring), `src/models/commerce.py` (`Rsvp` docstring)
- Test: `tests/integration/test_rsvp_approval_flow.py`

**Step 1: Write the failing tests**

```python
async def test__rsvp_flow__failed_approval_leaves_no_booking(
    migrated_engine: AsyncEngine,
    family: Family,
    local_deps: ServiceDeps,
    mocker: MockerFixture,
) -> None:
    approval_id = await _request_rsvp(migrated_engine, local_deps, family)
    mocker.patch.object(IdempotencyRepository, "complete", side_effect=RuntimeError("boom"))

    async with _builder(migrated_engine, local_deps) as builder:
        with raises(RuntimeError):
            await builder.approvals().approve(
                family.parent_id, approval_id, idempotency_key="key-1"
            )

    async with AsyncSession(migrated_engine) as session:
        status = (await session.execute(select(PurchaseApproval.status))).scalar_one()
    assert status is ApprovalStatus.PENDING
    assert await _rsvps(migrated_engine) == []


async def test__rsvp_flow__failed_direct_booking_leaves_no_booking(
    migrated_engine: AsyncEngine,
    family: Family,
    local_deps: ServiceDeps,
    mocker: MockerFixture,
) -> None:
    await _allow_token_spend(migrated_engine, family)
    mocker.patch.object(AuditService, "has_entry", side_effect=RuntimeError("boom"))

    async with _builder(migrated_engine, local_deps) as builder:
        with raises(RuntimeError):
            await builder.rsvps().request(family.child_id, family.trainer_id, family.event_id)

    assert await _rsvps(migrated_engine) == []
```

Imports: `MockerFixture` from `pytest_mock`, `IdempotencyRepository` from `src.repositories.idempotency`, `AuditService` from `src.services.audit`.

**Step 2:** `uv run pytest tests/integration/test_rsvp_approval_flow.py -k failed_` — FAIL, one `Rsvp` row survives in both.

**Step 3: Implement** in `src/integrations/local_commerce.py`. Replace the class docstring and `__init__`, add `joined`:

```python
class LocalPurchaseGateway:
    """Local ledger. Joins the caller's transaction, so booking and approval commit together.

    Without a caller it uses its own transaction. Idempotent by `approval_id`.
    """

    def __init__(
        self, sessions: SessionFactory, clock: Clock, *, caller: AsyncSession | None = None
    ) -> None:
        self._sessions = sessions
        self._clock = clock
        self._caller = caller

    def joined(self, session: AsyncSession) -> Self:
        return type(self)(self._sessions, self._clock, caller=session)
```

Add as the last method of the class:

```python
    @asynccontextmanager
    async def _transaction(self) -> AsyncIterator[AsyncSession]:
        if self._caller is not None and self._caller.in_transaction():
            # Savepoint: a refusal or database error leaves the caller's transaction usable.
            async with self._caller.begin_nested():
                yield self._caller
            return
        async with self._sessions() as session, session.begin():
            yield session
```

In both `complete` and `cancel` replace `async with self._sessions() as session, session.begin():` with `async with self._transaction() as session:`. Imports: `AsyncIterator` from `collections.abc`, `asynccontextmanager` from `contextlib`, `Self` from `typing`.

`src/services/factory.py`: import `LocalPurchaseGateway` from `src.integrations.local_commerce`; use `purchases=self._purchases(),` in both `approvals()` and `rsvps()`; add with the private builders:

```python
    def _purchases(self) -> PurchaseGateway:
        gateway = self._deps.purchases
        if isinstance(gateway, LocalPurchaseGateway):
            return gateway.joined(self._session)
        return gateway
```

Docstrings:
- `PurchaseGateway` (`src/core/ports.py`): replace "It MUST NOT use the caller's database session." with "An adapter for an external service MUST NOT use the caller's database session; the local ledger adapter joins it so both commit or roll back together."
- `_book` (`src/services/rsvps.py`): replace the last two sentences with "The local adapter writes in this transaction; an external one commits on its own, and a retry then writes the missing audit row."
- `Rsvp` (`src/models/commerce.py`): replace the "NO foreign keys" paragraph with "No foreign keys: cancellation tombstones have no player or event."

**Step 4:** `uv run pytest tests/integration/test_rsvp_approval_flow.py tests/integration/test_local_commerce.py tests/integration/test_approval_service.py tests/integration/test_rsvp_races.py tests/integration/test_approval_races.py tests/unit/test_config.py` — PASS.

**Step 5:** `git commit -m "fix(commerce): book in the approval transaction (TASK-001 US-01.05)"`

---

### Task 6: Re-check commitments under the link lock (01.04#3)

All three unlink paths need it: `PlayerService.remove_trainer`, `PlayerService.delete`, `TrainerPlayersService.end_link`. Bookings hold the same link row `FOR UPDATE`, so once the unlinker has the lock every earlier booking is committed and visible.

**Files:**
- Modify: `src/services/players.py`, `src/services/trainer_players.py`, `src/services/commitments.py`, `src/core/ports.py` (`RsvpGateway` docstring)
- Test: `tests/integration/test_rsvp_approval_flow.py`, `tests/integration/test_player_service.py`, `tests/integration/test_trainer_players_service.py`

**Step 1: Write the failing race test** (in `test_rsvp_approval_flow.py`, after Task 5)

```python
@mark.parametrize("path", ["parent_unlink", "parent_delete", "trainer_unlink"])
async def test__rsvp_flow__booking_made_after_the_first_check_blocks_the_unlink(
    path: str, migrated_engine: AsyncEngine, family: Family, local_deps: ServiceDeps
) -> None:
    approval_id = await _request_rsvp(migrated_engine, local_deps, family)

    async def book() -> None:
        async with _builder(migrated_engine, local_deps) as builder:
            await builder.approvals().approve(
                family.parent_id, approval_id, idempotency_key="key-1"
            )

    racing = replace(local_deps, rsvp=_BookAfterFirstCheck(local_deps.rsvp, book))

    async with _builder(migrated_engine, racing) as builder:
        with raises(DomainError) as blocked:
            if path == "parent_unlink":
                await builder.players().remove_trainer(
                    family.parent_id, family.kid_id, family.trainer_id
                )
            elif path == "parent_delete":
                await builder.players().delete(family.parent_id, family.kid_id)
            else:
                await builder.trainer_players().end_link(
                    trainer_id=family.trainer_id, player_profile_id=family.kid_id
                )

    async with AsyncSession(migrated_engine) as session:
        link_status = (await session.execute(select(TrainerPlayerLink.status))).scalar_one()
    assert blocked.value.code is ErrorCode.ACTIVE_COMMITMENTS
    assert link_status is LinkStatus.ACTIVE
```

With the helper at the bottom of the module:

```python
class _BookAfterFirstCheck:
    """Books right after the unlocked check answered "nothing blocks"."""

    def __init__(self, inner: RsvpGateway, book: Callable[[], Awaitable[None]]) -> None:
        self._inner = inner
        self._book = book
        self._is_booked = False

    async def future_paid_commitment_ids(
        self, *, player_profile_id: UUID, trainer_ids: Sequence[UUID]
    ) -> Sequence[UUID]:
        found = await self._inner.future_paid_commitment_ids(
            player_profile_id=player_profile_id, trainer_ids=trainer_ids
        )
        if not self._is_booked:
            self._is_booked = True
            await self._book()
        return found
```

Imports: `Awaitable, Callable, Sequence` from `collections.abc`, `RsvpGateway` from `src.core.ports`, `LinkStatus` from `src.models.enums`, `TrainerPlayerLink` from `src.models.profiles`.

**Step 2:** `uv run pytest tests/integration/test_rsvp_approval_flow.py -k first_check` — 3 FAIL with "DID NOT RAISE".

**Step 3: Implement**

`PlayerService.remove_trainer`, second transaction, after the `INACTIVE` early return and before `link.status = ...`:

```python
            # Again under the link lock: a booking may have landed since the unlocked check.
            await self._commitments.ensure_none(player_id, [trainer_id])
```

`PlayerService.delete`, inside `if {link.trainer_id for link in links} <= checked:` before the loop:

```python
                    # Again under the link locks: a booking may have landed since phase 2.
                    await self._commitments.ensure_none(player_id, sorted(checked))
```

`TrainerPlayersService.end_link`, second transaction, directly before `link.status = LinkStatus.INACTIVE`:

```python
            # Again under the link lock: a booking may have landed since the unlocked check.
            await self._commitments.ensure_none(player_profile_id, [trainer_id])
```

Docstrings:
- `end_link`: "Idempotent. Commitments are checked without locks, then again under the link lock (01.04#3)."
- `delete`: replace the "known check-then-act gap" sentence with "Phase 3 repeats the check under the link locks."
- `remove_trainer`: "Soft unlink. Commitments are checked twice, as in `delete`."
- `CommitmentGuard`: replace "Callers must not hold DB locks while awaiting it." with "Called once without locks and again under the link lock; the call is bounded by a timeout."
- `RsvpGateway`: replace "Callers must not hold DB locks while awaiting it and must bound it with a timeout" with "The unlink calls it again while holding the link lock, so it must only read, take no identity locks, see committed bookings, and be bounded by a timeout".

**Step 4: Update the call assertions that now see two calls**
- `tests/integration/test_player_service.py:295-296`: `rsvp.calls == [(player_id, tuple(trainer_ids))] * 2` and `in_transaction == [False, True]`. `ensure_none` receives sorted ids in phase 3; if `trainer_ids` is not sorted in the test, assert with `sorted(trainer_ids)` in both entries.
- `tests/integration/test_player_service.py:542-543`: `rsvp.calls == [(player_id, (trainer_id,))] * 2` and `in_transaction == [False, True]`.
- `tests/integration/test_trainer_players_service.py:152` is a blocked case (first check raises): unchanged.

**Step 5:** `uv run pytest tests/integration/test_rsvp_approval_flow.py tests/integration/test_player_service.py tests/integration/test_trainer_players_service.py tests/e2e/test_me_players.py tests/e2e/test_trainer_players_routes.py` — PASS.

**Step 6:** `git commit -m "fix(players): re-check commitments under the link lock (TASK-001 US-01.04)"`

---

### Task 7: Erase a child login on its own (01.13#1)

Confirm D6 with the DPO before merge.

**Files:**
- Modify: `src/services/erasure.py`, `src/repositories/erasure.py`, `src/core/errors.py` (remove `CHILD_LOGIN_ERASURE_UNSUPPORTED`, enum member and status), `src/api/v1/admin/routes.py` (remove it from `erase_user` responses)
- Test: `tests/e2e/test_admin_review_findings.py`, `tests/e2e/test_admin_erasure.py`

**Step 1: Write the failing test.** In `test_admin_review_findings.py` replace `test__erase_child_login__is_rejected_and_changes_nothing` (keep its arrange code up to and including the `profile.emergency_contact` block; move the module docstring's M5 sentence to "M5: a child login is erased with the profile it signs in to."):

```python
    response = await client.delete(f"{_USERS}/{child_id}", headers=headers)

    async def stored(session: AsyncSession) -> tuple[PlayerProfile, UserStatus, UserStatus]:
        statement = select(PlayerProfile).where(PlayerProfile.id == profile_id)
        row = (
            await session.execute(statement.execution_options(populate_existing=True))
        ).scalar_one()
        statuses = select(User.status).where(User.id == child_id)
        parent_statuses = select(User.status).where(User.id == parent_id)
        return (
            row,
            (await session.execute(statuses)).scalar_one(),
            (await session.execute(parent_statuses)).scalar_one(),
        )

    row, child_status, parent_status = await read(db_session, stored)

    assert response.status_code == HTTPStatus.OK, response.text
    assert response.json()["erased_dependent_count"] == 0
    assert (row.display_name, row.birth_date, row.school, row.emergency_contact, row.is_active) == (
        "Deleted Player",
        None,
        None,
        None,
        False,
    )
    assert (child_status, parent_status) == (UserStatus.DELETED, UserStatus.ACTIVE)
    residue = {
        needle: columns
        for needle in ("ottoline", "vexley", "child@example.com")
        if (columns := await text_columns_containing(db_session, needle))
    }
    assert residue == {}
```

**Step 2:** `uv run pytest tests/e2e/test_admin_review_findings.py -k child_login` — FAIL with 409.

**Step 3: Implement**

`src/repositories/erasure.py`:

```python
    async def child_login_profiles(self, login_user_id: UUID) -> list[PlayerProfile]:
        """Dependent profiles this user signs in to but does not own."""
        result = await self._session.execute(
            select(PlayerProfile)
            .where(
                PlayerProfile.login_user_id == login_user_id,
                PlayerProfile.owner_user_id != login_user_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        return list(result.scalars())
```

Change `scrub_approvals` to also cover approvals about the erased player profiles:

```python
    async def scrub_approvals(self, user_ids: list[UUID], profile_ids: list[UUID]) -> None:
        """Nothing stays open, no parent free text, and no stored response survives."""
        theirs = or_(
            PurchaseApproval.parent_user_id.in_(user_ids),
            PurchaseApproval.player_profile_id.in_(profile_ids),
        )
```

and replace its `IdempotencyKey` delete condition with:

```python
            .where(
                or_(
                    IdempotencyKey.principal_id.in_(user_ids),
                    # A parent's stored response about this player carries the note.
                    IdempotencyKey.response_body["player_profile_id"].astext.in_(
                        [str(profile_id) for profile_id in profile_ids]
                    ),
                )
            )
```

`src/services/erasure.py`, in `erase`:

1. Before `target = ...` insert the parent lock (parent row first is the order used by profile delete and approvals, which avoids a deadlock), and delete the whole `parent_id = ...` / `if parent_id is not None: raise ...` block:

```python
            parent_id = await self._erasure.parent_of_child_login(target_id)
            if parent_id is not None:
                await self._users.get_for_update(parent_id)
```

2. Replace `profiles = ...` / `users = ...`:

```python
            owned = await self._erasure.owned_profiles(target.id)
            profiles = [*owned, *await self._erasure.child_login_profiles(target.id)]
            users = [target, *await self._child_logins(owned)]
```

3. `await self._erasure.scrub_approvals(user_ids, [p.id for p in profiles])`
4. `dependents = sum(1 for profile in owned if profile.is_dependent)`
5. After the transaction, invalidate the parent's cached tenant context too:

```python
        cached = user_ids if parent_id is None else [*user_ids, parent_id]
        await invalidate_after_commit(self._cache.invalidate_many(cached), user_count=len(cached))
```

6. Docstring: "Check order (R-02): 404, 403 (admin or self), ALREADY_ERASED, TENANT_NOT_EMPTY (trainer). A child login is erased with the dependent profile it signs in to (01.13#1)."

Remove the error code from `src/core/errors.py` and `src/api/v1/admin/routes.py`. In `tests/e2e/test_admin_erasure.py` delete `test__openapi__erasure_lists_child_login_conflict`. Then `grep -rn CHILD_LOGIN_ERASURE src tests` — no output.

**Step 4:** `uv run pytest tests/e2e/test_admin_review_findings.py tests/e2e/test_admin_erasure.py tests/integration/test_erasure_race.py tests/integration/test_erasure_concurrency_findings.py tests/unit/test_errors.py tests/unit/test_openapi_schema.py` — PASS.

**Step 5:** `git commit -m "feat(admin)!: erase a child login with its player profile (TASK-001 US-01.13)"`

---

### Task 8: Read-only content for players, including children (01.06#3)

**Files:**
- Create: `src/models/content.py`, `src/db/migrations/versions/0010_content_items.py`, `src/repositories/content.py`, `src/services/content.py`, `src/api/v1/content/__init__.py` (empty), `src/api/v1/content/routes.py`, `src/api/v1/content/schemas.py`
- Modify: `src/db/migrations/env.py`, `src/services/factory.py`, `src/api/providers.py`, `src/api/v1/router.py`, `src/api/openapi_examples.py`, `tests/helpers.py`, `tests/conftest.py` (`_truncate`), `tests/integration/test_migrations.py` (`_EXPECTED_TABLES`, and the model imports if it lists them), `tests/e2e/test_permission_matrix.py`
- Test: `tests/e2e/test_content_routes.py`

**Step 1: Write the failing test** (`tests/e2e/test_content_routes.py`)

```python
from http import HTTPStatus

from httpx import AsyncClient
from pytest import mark
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.security import PasswordHasher
from tests.e2e.conftest import bearer, login
from tests.fakes.clock import FrozenClock
from tests.helpers import (
    create_content,
    create_player_profile,
    create_trainer,
    create_user,
    link_player,
)

pytestmark = mark.integration


async def test__content__child_reads_only_the_content_of_their_own_trainer(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, clock: FrozenClock
) -> None:
    trainer = await create_trainer(db_session, hasher)
    other = await create_trainer(db_session, hasher, email="o@example.com", slug="o")
    parent = await create_user(db_session, hasher, email="parent@example.com")
    child = await create_user(db_session, hasher, email="child@example.com")
    kid = await create_player_profile(db_session, parent, is_dependent=True, login_user=child)
    await link_player(db_session, trainer, kid, linked_at=clock.now())
    mine = await create_content(db_session, trainer, title="Warm-up")
    await create_content(db_session, other, title="Not yours")
    headers = bearer((await login(client, "child@example.com"))["access_token"])

    response = await client.get("/api/v1/content", headers=headers)

    assert response.status_code == HTTPStatus.OK, response.text
    assert [(item["id"], item["title"]) for item in response.json()["items"]] == [
        (str(mine.id), "Warm-up")
    ]
```

In `tests/helpers.py` (import `ContentItem` from `src.models.content`):

```python
async def create_content(session: AsyncSession, trainer: User, *, title: str) -> ContentItem:
    item = ContentItem(id=uuid7(), trainer_id=trainer.id, title=title, body="Text")
    async with session.begin():
        session.add(item)
    return item
```

Add the matrix row after the `/events` rows:

```python
    Row(HTTPMethod.GET, "/content", _NO, _NO, _OK, _OK, _NO),
```

**Step 2:** `uv run pytest tests/e2e/test_content_routes.py` — FAIL with ImportError on `src.models.content`.

**Step 3: Implement**

`src/models/content.py`:

```python
"""Minimal Epic-04 slice: content a trainer's players can read."""

from uuid import UUID, uuid7

from sqlalchemy import ForeignKey, Index, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from src.db.base import Base
from src.models.columns import TimestampMixin


class ContentItem(TimestampMixin, Base):
    __tablename__ = "content_items"
    __table_args__ = (Index("ix_content_items_trainer_created", "trainer_id", "created_at", "id"),)

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid7)
    trainer_id: Mapped[UUID] = mapped_column(
        ForeignKey("trainer_profiles.user_id", ondelete="RESTRICT")
    )
    title: Mapped[str] = mapped_column(String(120))
    body: Mapped[str] = mapped_column(Text)
```

Add `content` to the model import in `src/db/migrations/env.py`.

`src/db/migrations/versions/0010_content_items.py`:

```python
"""read-only content items

Revision ID: 0010
Revises: 0009
"""

from os import environ
from re import fullmatch

import sqlalchemy as sa
from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "content_items",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("trainer_id", sa.Uuid(), nullable=False),
        sa.Column("title", sa.String(120), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.PrimaryKeyConstraint("id", name="pk_content_items"),
        sa.ForeignKeyConstraint(
            ["trainer_id"],
            ["trainer_profiles.user_id"],
            name="fk_content_items_trainer_id_trainer_profiles",
            ondelete="RESTRICT",
        ),
    )
    op.create_index(
        "ix_content_items_trainer_created", "content_items", ["trainer_id", "created_at", "id"]
    )
    _grant_app_role()


def downgrade() -> None:
    op.drop_table("content_items")


def _grant_app_role() -> None:
    """Read only: the service has no content write path."""
    role = environ.get("APP_DB_ROLE")
    if not role:
        return
    if fullmatch(r"[a-z_][a-z0-9_]{0,62}", role) is None:
        raise ValueError("APP_DB_ROLE must be a lower-case SQL identifier")
    quoted = op.get_bind().dialect.identifier_preparer.quote(role)
    op.execute(f"GRANT SELECT ON content_items TO {quoted}")
```

`src/repositories/content.py`:

```python
from collections.abc import Sequence
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.pagination import PageRequest
from src.models.content import ContentItem
from src.repositories.keyset import keyset_after


class ContentRepository:
    """Every read takes the tenant id."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def list_for_trainer(
        self, trainer_id: UUID, page: PageRequest
    ) -> Sequence[ContentItem]:
        result = await self._session.execute(
            select(ContentItem)
            .where(
                ContentItem.trainer_id == trainer_id,
                keyset_after(ContentItem.created_at, ContentItem.id, page.after),
            )
            .order_by(ContentItem.created_at, ContentItem.id)
            .limit(page.fetch_size)
        )
        return result.scalars().all()
```

`src/services/content.py`:

```python
from uuid import UUID

from src.core.pagination import Cursor, PageRequest, build_page
from src.db.session import UnitOfWork
from src.models.content import ContentItem
from src.repositories.content import ContentRepository


class ContentService:
    def __init__(self, *, uow: UnitOfWork, content: ContentRepository) -> None:
        self._uow = uow
        self._content = content

    async def list_for_trainer(
        self, trainer_id: UUID, page: PageRequest
    ) -> tuple[list[ContentItem], str | None]:
        async with self._uow.begin():
            rows = await self._content.list_for_trainer(trainer_id, page)
        return build_page(rows, page.limit, key=lambda row: Cursor(row.created_at, row.id))
```

`src/api/v1/content/schemas.py`:

```python
from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict


class ContentResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    trainer_id: UUID
    title: str
    body: str
    created_at: datetime
```

`src/api/v1/content/routes.py`:

```python
from typing import Annotated

from fastapi import APIRouter, Depends

from src.api.deps import TenantScope, require_role, require_tenant_scope
from src.api.providers import get_content_service
from src.api.v1.common.pagination import PageDep
from src.api.v1.common.responses import error_responses
from src.api.v1.common.schemas import CursorPage
from src.api.v1.content.schemas import ContentResponse
from src.core.errors import ErrorCode
from src.models.enums import Role
from src.services.content import ContentService

router = APIRouter(
    prefix="/content",
    tags=["content"],
    dependencies=[Depends(require_role(Role.PLAYER)), Depends(require_tenant_scope)],
)


@router.get(
    "",
    response_model=CursorPage[ContentResponse],
    summary="Content of the current trainer",
    operation_id="content_list",
    responses=error_responses(
        ErrorCode.UNAUTHENTICATED, ErrorCode.FORBIDDEN, ErrorCode.VALIDATION_ERROR
    ),
)
async def list_content(
    page: PageDep,
    scope: Annotated[TenantScope, Depends(require_tenant_scope)],
    service: Annotated[ContentService, Depends(get_content_service)],
) -> CursorPage[ContentResponse]:
    items, next_cursor = await service.list_for_trainer(scope.trainer_id, page)
    return CursorPage(
        items=[ContentResponse.model_validate(item) for item in items], next_cursor=next_cursor
    )
```

Wiring:

```python
# src/services/factory.py (import ContentRepository, ContentService)
    def content(self) -> ContentService:
        return ContentService(uow=self._uow(), content=ContentRepository(self._session))


# src/api/providers.py (import ContentService)
async def get_content_service(builder: BuilderDep) -> ContentService:
    return builder.content()


# src/api/v1/router.py, after events_router
from src.api.v1.content.routes import router as content_router

api_router.include_router(content_router)


# src/api/openapi_examples.py (import schemas as content)
_CONTENT = {"id": _ID, "trainer_id": _TRAINER_ID, "title": "Warm-up", "body": "Text", "created_at": _AT}
    content.ContentResponse: _CONTENT,
    common.CursorPage[content.ContentResponse]: {"items": [_CONTENT], "next_cursor": None},
```

Add `content_items` to the `TRUNCATE` list in `tests/conftest.py` and to `_EXPECTED_TABLES` in `tests/integration/test_migrations.py`.

**Step 4:** `uv run ruff format src tests && uv run pytest tests/e2e/test_content_routes.py tests/e2e/test_permission_matrix.py tests/integration/test_migrations.py tests/unit/test_route_guards.py tests/unit/test_openapi_schema.py` — PASS.

**Step 5:** `git commit -m "feat(content): add read-only content for players (TASK-001 US-01.06)"`

---

### Task 9: Specs and full verification

**Files:** `specs/api-designer-spec.md`, `specs/architect-architecture.md`, `docs/adrs/docs-generator-adr-0002-access-token-revocation-gap.md`

**Step 1:** Read `specs/MANIFEST.md`, then update:
- `api-designer-spec.md`: remove the `CHILD_LOGIN_ERASURE_UNSUPPORTED` row (line 95) and its mention at line 1025, describing child erasure instead; add `GET /content`; state the 404 rule for trainer coach availability and 403 for impersonated callers on every `/admin/*` route; note status is read per request (line 1002).
- `architect-architecture.md`: line 488 (child erasure no longer deferred); record D2 (audit cut-off removed), D4 (local adapter transaction) and D5 (double commitment check).
- ADR-0002: status is no longer served from the 30 s principal cache; role and tenant context still are, and `fid` revocation is still not checked.

**Step 2: Full gate**

```bash
uv run ruff check . && uv run ruff format --check . && uv run mypy src tests && uv run pytest
```

Expected: all PASS. Any remaining failure goes to `debugger`; do not skip tests. Go through `.claude/DOD.md` (Standard tier).

**Step 3:** `git commit -m "docs(spec): record the final Epic-01 criteria changes (TASK-001)"`

**Step 4:** Re-check the 8 criteria against the branch. They count as closed on `origin/development` only after the branch is merged.
