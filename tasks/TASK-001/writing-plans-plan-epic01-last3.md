# Epic-01 Last Three Partial Criteria Implementation Plan

**Task:** TASK-001

> **For Claude:** Use `git-worktrees` to create isolated workspace, then implement with `coder` skill.

**Goal:** Close 01.04#1, 01.06#4 and 01.07#6, found partial on `origin/development` at `62f343e`.

**Architecture:** Three independent changes inside the existing layering (routes, services, repositories, jobs). No migration, no new route.

**Tech Stack:** Python 3.14, FastAPI/Starlette, SQLAlchemy 2.1 async, ARQ, pytest + testcontainers.

**Source spec:** `/home/r_zubok/work/courses/python-accelerator/Task/Epics/Epic-01_User_Management_Authentication_SPEC.md` (sections 9 and 12). Other paths are relative to the repository root.

---

## Decisions to confirm before coding

| # | Decision | Alternative / risk |
|:--|:---|:---|
| B1 | 01.04#1: only the "parent is linked to this trainer" check is skipped for an existing ACTIVE link. An inactive or erased trainer still gets 404. | "Already linked => 200" read without any exception would also answer 200 for an inactive trainer. |
| B2 | 01.06#4: the once-per-day throttle (decision P4-D7) is removed. | The child can cause repeated mail to the parent. It is bounded by `REGISTER_PER_IP` (10 per 60 s per IP) and by B3. This is not a tight bound. |
| B3 | ARQ job id is `notify_parent_share_link_blocked:<player_profile_id>:<share_link_id>` ("both ids", section 12). ARQ drops an enqueue while a job with the same id is still queued or running. | Every attempt enqueues, but attempts made before the worker finishes produce one mail. A unique id per attempt would contradict section 12. |
| B4 | Every existing ShareLink notifies: player or coach kind, also expired, deactivated or used up. An unknown code does not. | An unknown code has no `share_link_id`, so the specified payload cannot be built. |
| B5 | An impersonated attempt still sends no notice. | The child did not make it (existing behaviour and test). If "every" includes it, drop the `act_user_id is None` condition and invert that test. |
| B6 | The job signature changes with no compatibility shim. | Jobs queued with `child_user_id` before a deploy would fail. Drain the queue first if any environment has a backlog. |

## Rules for every task

- Run tests with `uv run pytest <path> -q`. Integration and e2e tests need Docker.
- Before each commit run `/verify`, then `uv run ruff check . && uv run ruff format --check . && uv run mypy .`.
- Commit messages end with `Co-Authored-By: Claude Sonnet 5.6 <noreply@anthropic.com>`.

**Baseline:** `uv run pytest -q` must pass before Task 1. Record the count.

---

### Task 1: Already linked trainer returns 200 (01.04#1)

**Files:**
- Modify: `src/services/players.py` (`PlayerService.add_trainer`)
- Test: `tests/integration/test_player_service.py`, `tests/e2e/test_me_players.py`

**Step 1: Write the failing tests**

In `tests/integration/test_player_service.py` (all names used are already imported there; add `link_player` or `create_player_profile` to the `tests.helpers` import only if ruff reports them missing):

```python
async def test__players__add_trainer_reports_existing_link_without_a_parent_link(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    trainer: User,
    hasher: PasswordHasher,
    clock: FrozenClock,
) -> None:
    parent = await create_user(db_session, hasher, email="unlinked@example.com")
    child = await create_player_profile(db_session, parent, is_dependent=True)
    await link_player(db_session, trainer, child, linked_at=clock.now())
    parent_id, player_id, trainer_id = parent.id, child.id, trainer.id

    link, is_new = await builder.players().add_trainer(parent_id, player_id, trainer_id)

    assert (link.trainer_id, is_new) == (trainer_id, False)
```

In `tests/e2e/test_me_players.py` (reuse the module's existing imports; add the missing ones from `tests.helpers` and `tests.e2e.conftest`):

```python
async def test__me_players__add_already_linked_trainer_without_parent_link_returns_200(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, clock: FrozenClock
) -> None:
    trainer = await create_trainer(db_session, hasher)
    parent = await create_user(db_session, hasher, email="unlinked@example.com")
    child = await create_player_profile(db_session, parent, is_dependent=True)
    await link_player(db_session, trainer, child, linked_at=clock.now())
    path = f"/api/v1/me/players/{child.id}/trainers"
    body = {"trainer_id": str(trainer.id)}
    tokens = await login(client, "unlinked@example.com")

    response = await client.post(path, json=body, headers=bearer(tokens["access_token"]))

    assert response.status_code == HTTPStatus.OK
    assert response.json()["trainer_id"] == body["trainer_id"]
```

**Step 2: Run and confirm failure**

Run: `uv run pytest tests/integration/test_player_service.py tests/e2e/test_me_players.py -q -k "without_a_parent_link or without_parent_link"`
Expected: 2 failed (`DomainError: Not found.` and `404 != 200`).

**Step 3: Implement**

In `add_trainer`, delete these two lines that stand before the trainer lock:

```python
            if trainer_id not in await self._tenancy.player_trainer_ids(owner_id):
                raise _not_found()
```

and re-add the check after `is_new` is known. Keep the trainer lock before the link row lock (same lock order as before):

```python
            # Blocks erasure and deactivation of the trainer until commit (TASK-002 R-02).
            if not await self._users.lock_active_trainer_for_share(trainer_id):
                raise _not_found()
            link = await self._players.get_link(trainer_id, profile.id, for_update=True)
            is_new = link is None or link.status is LinkStatus.INACTIVE
            if is_new:
                # Only a new or restored link needs the parent's own link (01.04#1).
                if trainer_id not in await self._tenancy.player_trainer_ids(owner_id):
                    raise _not_found()
                share_link_id = await self._players.own_share_link_id(owner_id, trainer_id)
```

The rest of the method is unchanged. `_owned` still runs first, so another parent's child stays 404.

**Step 4: Run**

Run: `uv run pytest tests/integration/test_player_service.py tests/e2e/test_me_players.py -q`
Expected: all pass, including `add_trainer_needs_an_active_trainer_linked_to_the_parent` (both cases).

**Step 5: Commit**

```bash
git add src/services/players.py tests/integration/test_player_service.py tests/e2e/test_me_players.py
git commit -m "fix(players): report an existing trainer link without a parent link (TASK-001)"
```

---

### Task 2: Every blocked child redemption notifies the parent (01.06#4)

**Files:**
- Modify: `src/repositories/share_links.py`, `src/services/registration.py`, `src/services/factory.py` (`ServiceBuilder.registration`), `src/jobs/identity_jobs.py` (`notify_parent_share_link_blocked`), `src/core/rate_limit.py`, `README.md` (job table), `specs/api-designer-spec.md` (`CHILD_CANNOT_REDEEM` row)
- Test: `tests/integration/test_registration_service.py`, `tests/integration/test_identity_jobs.py`

**Step 1: Rewrite the service tests**

In `tests/integration/test_registration_service.py`:

a) Replace `test__redeem__child_is_refused_and_parent_notice_is_queued_once_a_day` with:

```python
async def test__redeem__every_blocked_child_attempt_queues_a_parent_notice(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    static_link: ShareLink,
    hasher: PasswordHasher,
    job_queue: InMemoryJobQueue,
) -> None:
    child = await _create_child(db_session, hasher)
    profile = (await _rows(db_session, PlayerProfile))[0]
    service = builder.registration()
    code, child_id = static_link.code, child.id
    link_id, profile_id = static_link.id, profile.id

    for _ in range(3):
        with raises(DomainError):
            await service.redeem(code, user_id=child_id, player_profile_ids=(), ctx=make_ctx())

    notice = (
        JobName.NOTIFY_PARENT_SHARE_LINK_BLOCKED,
        f"notify_parent_share_link_blocked:{profile_id}:{link_id}",
        {"player_profile_id": str(profile_id), "share_link_id": str(link_id)},
    )
    assert [(item.job, item.job_id, item.kwargs) for item in job_queue.sent] == [notice] * 3
```

b) Replace `test__redeem__child_with_coach_link_is_refused_without_a_parent_notice` with:

```python
async def test__redeem__child_with_coach_link_is_refused_and_the_parent_is_notified(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    coach_link: ShareLink,
    hasher: PasswordHasher,
    job_queue: InMemoryJobQueue,
) -> None:
    child = await _create_child(db_session, hasher)

    with raises(DomainError) as raised:
        await _redeem(builder.registration(), coach_link, child)

    assert raised.value.code is ErrorCode.CHILD_CANNOT_REDEEM
    assert [item.job for item in job_queue.sent] == [JobName.NOTIFY_PARENT_SHARE_LINK_BLOCKED]
```

c) Add:

```python
@mark.parametrize("state", ["deactivated", "expired"])
async def test__redeem__child_with_unusable_link_still_notifies_the_parent(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    trainer: User,
    hasher: PasswordHasher,
    job_queue: InMemoryJobQueue,
    clock: FrozenClock,
    state: str,
) -> None:
    link = await create_share_link(
        db_session,
        trainer,
        is_active=state != "deactivated",
        expires_at=clock.now() - timedelta(days=1) if state == "expired" else None,
    )
    child = await _create_child(db_session, hasher)

    with raises(DomainError) as raised:
        await _redeem(builder.registration(), link, child)

    assert raised.value.code is ErrorCode.CHILD_CANNOT_REDEEM
    assert [item.job for item in job_queue.sent] == [JobName.NOTIFY_PARENT_SHARE_LINK_BLOCKED]
```

If a database check constraint rejects an expiry on a `player_static` link, build the expired case from a coach link (`kind=ShareLinkKind.COACH_UNIQUE, target_email=_EMAIL`).

d) Delete `test__redeem__child_refusal_survives_a_redis_outage` and `test__redeem__unknown_code_does_not_use_up_the_daily_parent_notice`: the limiter they exercise is removed. A queue outage is already covered in `tests/unit/test_arq_queue.py`.

e) In `test__redeem__child_refusal_survives_a_database_error_and_keeps_the_notice`, patch `"find_id_by_code"` instead of `"find_redeemable"`.

Keep the unknown-code and impersonation tests.

**Step 2: Change the job test**

In `test__notify_parent_share_link_blocked__mails_only_the_parent`, keep the profile and call the job with the new payload:

```python
    profile = await create_player_profile(
        db_session, parent, is_dependent=True, login_user=child_user
    )
    ...
    await notify_parent_share_link_blocked(
        _ctx(session_factory_for_jobs, sender, settings, clock),
        player_profile_id=str(profile.id),
        share_link_id=str(uuid4()),
    )
```

Add `from uuid import uuid4` if it is not imported. Read `profile.id` into a local before later database calls if the object expires.

**Step 3: Run and confirm failure**

Run: `uv run pytest tests/integration/test_registration_service.py tests/integration/test_identity_jobs.py -q -k "blocked or child"`
Expected: FAIL (one notice instead of three, none for coach and unusable links, `unexpected keyword argument 'player_profile_id'`, missing attribute `find_id_by_code`).

**Step 4: Implement**

`src/repositories/share_links.py`, next to `find_trainer_id`:

```python
    async def find_id_by_code(self, code: str) -> UUID | None:
        """Any state: a blocked attempt on an expired or inactive link is still reported."""
        result = await self._session.execute(select(ShareLink.id).where(ShareLink.code == code))
        return result.scalar_one_or_none()
```

`src/services/registration.py`, replace `_notify_parent_of_blocked_link`:

```python
    async def _notify_parent_of_blocked_link(self, code: str, child_user_id: UUID) -> None:
        """Best effort: the refusal must reach the child even if the notice cannot be queued."""
        try:
            # A second transaction: the refusal rolled the first one back, with its queued jobs.
            async with self._uow.begin():
                share_link_id = await self._links.find_id_by_code(code)
                profile = await self._players.child_profile(child_user_id)
                if share_link_id is None or profile is None:
                    return
                job = JobName.NOTIFY_PARENT_SHARE_LINK_BLOCKED
                self._queue.enqueue_after_commit(
                    job,
                    job_id=f"{job.value}:{profile.id}:{share_link_id}",
                    player_profile_id=str(profile.id),
                    share_link_id=str(share_link_id),
                )
        except SQLAlchemyError, OSError:
            # asyncpg connect errors surface as OSError.
            _logger.warning(
                "share_link.notice_skipped", child_user_id=str(child_user_id), exc_info=True
            )
```

In the same file remove the `limiter` constructor parameter, `self._limiter`, and the `RedisError` and `rate_limit` imports. In `ServiceBuilder.registration()` remove the `limiter=...` argument. In `src/core/rate_limit.py` delete `SHARE_BLOCKED_NOTICE_PER_CHILD`.

`src/jobs/identity_jobs.py`:

```python
async def notify_parent_share_link_blocked(
    ctx: Mapping[str, Any], *, player_profile_id: str, share_link_id: str
) -> None:
    session_factory: SessionFactory = ctx["session_factory"]
    async with session_factory() as session, session.begin():
        profile = await PlayerRepository(session).get_profile(UUID(player_profile_id))
        recipient = None
        if profile is not None and profile.is_active:
            recipient = await _active_email(session, profile.owner_user_id)
    await _send_notice(
        ctx,
        recipient,
        EmailTemplate.SHARE_LINK_BLOCKED,
        JobName.NOTIFY_PARENT_SHARE_LINK_BLOCKED,
        "players",
        f"{player_profile_id}:{share_link_id}",
    )
```

**Step 5: Update the documentation**

- `README.md` job table row: `| \`notify_parent_share_link_blocked\` | every share link attempt by a child | emails the parent; attempts made while the same notice is still queued are merged |`
- `specs/api-designer-spec.md`, `CHILD_CANNOT_REDEEM` row: replace the once-per-day and redeemable-`player_static` wording with "Each attempt on an existing ShareLink (any kind or state) queues `notify_parent_share_link_blocked(player_profile_id, share_link_id)`, job id from both ids; not under impersonation; delivery is best effort and never changes the response."

**Step 6: Run**

Run: `uv run pytest tests/integration tests/unit tests/e2e/test_permission_matrix.py tests/e2e/test_register.py -q && uv run ruff check . && uv run mypy .`
Expected: all pass. Remove test imports ruff reports as unused.

Run: `grep -rn "SHARE_BLOCKED_NOTICE\|child_user_id=" src tests`
Expected: only the `share_link.notice_skipped` log line.

**Step 7: Commit**

```bash
git add src tests README.md specs/api-designer-spec.md
git commit -m "fix(share-links): notify the parent on every blocked child redemption (TASK-001)"
```

---

### Task 3: `X-Impersonated-By` on 500 and 503 (01.07#6)

**Root cause:** the 503 is returned before the header line in `impersonation_audit_middleware`. An unhandled exception propagates through `call_next`, and Starlette's outermost `ServerErrorMiddleware` renders the 500, so the middleware never sees a response. Fix both in `_render`, the way `X-Request-Id` already works: `request.state` is shared through the ASGI scope.

**Files:**
- Modify: `src/api/middleware.py`, `src/api/errors.py` (`_render`), `src/api/impersonation.py`
- Test: `tests/e2e/test_impersonation_audit.py`

**Step 1: Write the failing tests**

Add to the existing `test__impersonation_audit__write_failure_returns_503_and_skips_handler`:

```python
    assert response.headers["X-Impersonated-By"] == str(admin.id)
```

Add a test. The shared `client` fixture re-raises server errors, so it builds its own client:

```python
async def test__impersonation_audit__unhandled_error_response_has_the_header(
    app_state: AppState,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    builder: ServiceBuilder,
    mocker: MockerFixture,
) -> None:
    admin = await create_admin(db_session, hasher)
    target = await create_user(db_session, hasher, email="player@example.com")
    admin_id = str(admin.id)
    started = await builder.impersonation().start(
        admin_id=admin.id, target_id=target.id, reason="support ticket", ctx=make_ctx()
    )
    mocker.patch("src.services.profile.ProfileService.get_me", side_effect=RuntimeError("boom"))
    transport = ASGITransport(app=create_app(app_state), raise_app_exceptions=False)

    async with AsyncClient(transport=transport, base_url="http://test") as http:
        response = await http.get(_ME, headers=bearer(started.tokens.access_token))

    assert response.status_code == HTTPStatus.INTERNAL_SERVER_ERROR
    assert response.headers["X-Impersonated-By"] == admin_id
```

Imports to add: `from httpx import ASGITransport, AsyncClient`, `from src.api.state import AppState`, `from src.main import create_app`.

**Step 2: Run and confirm failure**

Run: `uv run pytest tests/e2e/test_impersonation_audit.py -q`
Expected: 2 failed with `KeyError: 'x-impersonated-by'`.

**Step 3: Implement**

`src/api/middleware.py`, move the constant here (avoids an import cycle, since `impersonation.py` imports `errors.py`):

```python
IMPERSONATED_BY_HEADER = "X-Impersonated-By"
```

`src/api/impersonation.py`: delete the local constant, import it from `src.api.middleware`, and mark the request before anything can fail:

```python
    if claims is None or claims.act is None:
        return await call_next(request)
    # Error rendering reads this: a 500 is built outside this middleware.
    request.state.impersonated_by = str(claims.act)
    try:
        await _record_request(request, state, claims, claims.act)
```

The success-path header assignment after `call_next` stays.

`src/api/errors.py`, import `IMPERSONATED_BY_HEADER` next to `REQUEST_ID_HEADER` and change the end of `_render`:

```python
    response_headers = {**headers, REQUEST_ID_HEADER: request_id}
    impersonated_by: str | None = getattr(request.state, "impersonated_by", None)
    if impersonated_by is not None:
        response_headers[IMPERSONATED_BY_HEADER] = impersonated_by
    return JSONResponse(
        status_code=status.value,
        content=body.model_dump(mode="json"),
        headers=response_headers,
    )
```

A handled error then gets the header set twice with the same value; assignment replaces, so it is not duplicated.

**Step 4: Run**

Run: `uv run pytest tests/e2e/test_impersonation_audit.py tests/e2e/test_impersonation_routes.py tests/e2e/test_r01_super_admin_forbidden.py tests/unit/test_error_handlers.py -q`
Expected: all pass.

**Step 5: Commit**

```bash
git add src/api tests/e2e/test_impersonation_audit.py
git commit -m "fix(impersonation): send X-Impersonated-By on 500 and 503 responses (TASK-001)"
```

---

## Final verification

Run: `uv run pytest -q && uv run ruff check . && uv run ruff format --check . && uv run mypy .`
Expected: all pass; test count = baseline + 3 (Task 1: +2; Task 2: two cases added and two tests deleted; Task 3: +1). Then check `.claude/DOD.md`.
