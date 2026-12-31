# TASK-002 R-01..R-04 Foundations and Trainer Link-End Endpoint Implementation Plan

**Task:** TASK-002

> **For Claude:** Use `git-worktrees` to create isolated workspace, then implement with `coder` skill.

**Goal:** Ship the code that can be built on the current repository for TASK-002 (new error codes, R-01 invariant test, tenant occupancy query, and `DELETE /trainer/players/{player_id}`), and register the R-01..R-04 acceptance items that must travel with the P3/P4 plans.

**Architecture:** Same layering as P2: route (`src/api/v1/trainer/routes.py`) -> service (`TrainerPlayersService`) -> repositories. The commitment check (Epic-02 `RsvpGateway`) is extracted from `PlayerService` into a shared `CommitmentGuard`, so the parent unlink and the trainer link-end use one rule. The RSVP call runs outside every DB transaction, then one short transaction deactivates the link and writes the audit row. The cache invalidation runs after commit.

**Tech Stack:** Python 3.14, FastAPI, SQLAlchemy 2 async, Postgres (testcontainers), fakeredis, pytest (`asyncio_mode=auto`, marker `integration` needs Docker), ruff, mypy, uv.

---

## Scope and repository reality check

Read before starting. Sources: `specs/architect-architecture.md` section "[TASK-002]", `specs/api-designer-spec.md` section "[TASK-002] DELETE /trainer/players/{player_id}", `tasks/TASK-002/brainstorm-design.md`.

The repository is at P2. Verified facts that shape this plan:

| Fact | Consequence |
|:---|:---|
| No `src/api/v1/admin/`, no approvals, no impersonation, no share-link redemption service, no `/me/players` routes, no `src/api/v1/trainer/` | R-02 erase check, R-03, R-04 and the R-01 route-level 403 tests have no code to attach to yet. They are registered in "Deferred acceptance items" below, not implemented here. |
| `require_role` already has no super_admin bypass (`src/api/deps.py`) | R-01 needs a regression test now, not a code change. |
| `get_principal` returns `401` for any token with `act` (impersonation is P3) | The audit row gets `act_user_id=principal.act`, which is always `None` today. The code path is correct for P3 without change. |
| There is no controller layer and no `get_tenant_principal`; routes call services built by `ServiceBuilder` | The spec snippet shows `TrainerPlayersController` and `get_tenant_principal`. This plan follows the code that exists: `require_role(Role.TRAINER)` + `require_tenant_scope` + `ServiceBuilder`. Do not introduce a controller layer for one endpoint (YAGNI). |
| `RsvpGateway.has_future_paid_commitments` returns `bool` | The spec says `ACTIVE_COMMITMENTS.details` = count only. The port cannot give a count. This plan returns no `details` (same as the parent unlink today). Needs a decision from the Epic-02 owner, see Open points. |
| `ErrorCode` has 39 members, pinned by `tests/unit/test_errors.py` | Task 1 updates the pinned count to 41. |

Out of scope: any change to migrations (no schema change in TASK-002), admin endpoints, approvals, impersonation.

---

### Task 1: Add `TENANT_NOT_EMPTY` and `TARGET_NOT_ACTIVE` error codes

**Files:**
- Modify: `src/core/errors.py` (enum after `ALREADY_ERASED`; status map)
- Modify: `tests/unit/test_errors.py:7` (count) and the parametrized mapping list

**Step 1: Write the failing test**

In `tests/unit/test_errors.py` change the count and add two mapping rows:

```python
_EXPECTED_COUNT = 41
```

```python
        (ErrorCode.TENANT_NOT_EMPTY, HTTPStatus.CONFLICT),
        (ErrorCode.TARGET_NOT_ACTIVE, HTTPStatus.CONFLICT),
```

**Step 2: Run test to verify it fails**

Run: `uv run pytest tests/unit/test_errors.py -q`
Expected: FAIL with `AttributeError: TENANT_NOT_EMPTY` (collection error) and the count assertion.

**Step 3: Write minimal implementation**

In `src/core/errors.py` add to `ErrorCode` (after `ALREADY_ERASED`):

```python
    TENANT_NOT_EMPTY = "TENANT_NOT_EMPTY"
    TARGET_NOT_ACTIVE = "TARGET_NOT_ACTIVE"
```

and to `_STATUS_BY_CODE` (after `ALREADY_ERASED`):

```python
    ErrorCode.TENANT_NOT_EMPTY: HTTPStatus.CONFLICT,
    ErrorCode.TARGET_NOT_ACTIVE: HTTPStatus.CONFLICT,
```

**Step 4: Run test to verify it passes**

Run: `uv run pytest tests/unit/test_errors.py -q`
Expected: PASS

**Step 5: Commit**

```bash
git add src/core/errors.py tests/unit/test_errors.py
git commit -m "feat(errors): add TENANT_NOT_EMPTY and TARGET_NOT_ACTIVE codes (TASK-002)"
```

---

### Task 2: R-01 regression test, `require_role` has no super_admin bypass

**Files:**
- Test: `tests/e2e/test_principal_deps.py` (append; read the file first and reuse its minimal-app fixtures if it has them)

Read `tests/e2e/test_principal_deps.py` before writing. Use the same style (minimal FastAPI app with dependency overrides is preferred by project rules; if the file already mounts a probe route, extend it).

**Step 1: Write the failing test**

The test builds a minimal FastAPI app with one route guarded by `require_role(Role.PLAYER)` and overrides `get_gated_principal` to return a `Principal` with `role=Role.SUPER_ADMIN`. It asserts `403` and `error_code == "FORBIDDEN"`.

```python
async def test__require_role__super_admin_is_not_a_player_bypass() -> None:
    app = FastAPI()
    register_exception_handlers(app)

    @app.get("/probe", dependencies=[Depends(require_role(Role.PLAYER))])
    async def probe() -> dict[str, str]:
        return {"ok": "true"}

    app.dependency_overrides[get_gated_principal] = lambda: Principal(
        user_id=uuid7(),
        role=Role.SUPER_ADMIN,
        trainer_id=None,
        family_id=uuid7(),
        act=None,
        must_change_password=False,
        email_verified=True,
        context_valid=True,
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        response = await http.get("/probe")

    assert response.status_code == HTTPStatus.FORBIDDEN
    assert response.json()["error_code"] == ErrorCode.FORBIDDEN
```

Imports needed: `FastAPI`, `Depends`, `ASGITransport`, `AsyncClient`, `uuid7`, `register_exception_handlers` (`src.api.errors`), `Principal`, `get_gated_principal`, `require_role` (`src.api.deps`), `Role`, `ErrorCode`, `HTTPStatus`. Check the error envelope key name in `src/api/errors.py` (`error_code`) before asserting.

**Step 2: Run test to verify it fails or passes**

Run: `uv run pytest tests/e2e/test_principal_deps.py -q -k super_admin_is_not_a_player_bypass`
Expected: PASS immediately (the invariant already holds). This is a guard test, not a red-green test. To prove it guards, temporarily add `or principal.role is Role.SUPER_ADMIN` to the check in `require_role`, confirm the test FAILS, then revert. Do not commit the temporary change.

**Step 3: Implementation**

None. Add a one-line comment above `require_role` in `src/api/deps.py`:

```python
# Invariant (TASK-002 R-01): no super_admin bypass. Admin acts as a parent only via impersonation.
```

**Step 4: Run**

Run: `uv run pytest tests/e2e/test_principal_deps.py -q`
Expected: PASS

**Step 5: Commit**

```bash
git add tests/e2e/test_principal_deps.py src/api/deps.py
git commit -m "test(auth): guard require_role against a super_admin bypass (TASK-002 R-01)"
```

---

### Task 3: Extract the shared commitment check (`CommitmentGuard`)

Pure refactor. The existing `tests/integration/test_player_service.py` is the safety net.

**Files:**
- Create: `src/services/commitments.py`
- Modify: `src/services/players.py` (remove `_RSVP_TIMEOUT_SECONDS`, `_ensure_no_commitments`; use the guard)
- Modify: `tests/integration/test_player_service.py:17,311` (monkeypatch target)

**Step 1: Update the existing test to the new location (fails first)**

In `tests/integration/test_player_service.py` replace the import `from src.services import players as players_module` with `from src.services import commitments as commitments_module` and the patch at line 311 with:

```python
    monkeypatch.setattr(commitments_module, "_RSVP_TIMEOUT_SECONDS", 0.01)
```

**Step 2: Run test to verify it fails**

Run: `uv run pytest tests/integration/test_player_service.py -q`
Expected: FAIL with `ImportError: cannot import name 'commitments'`.

**Step 3: Write minimal implementation**

`src/services/commitments.py`:

```python
from asyncio import timeout
from collections.abc import Sequence
from uuid import UUID

from src.core.errors import DomainError, ErrorCode
from src.core.ports import RsvpGateway

_RSVP_TIMEOUT_SECONDS = 3.0


class CommitmentGuard:
    """One rule for ending a trainer-player link, parent or trainer initiated (TASK-002 OI-02.1).

    Callers must not hold DB locks while awaiting it.
    """

    def __init__(self, rsvp: RsvpGateway) -> None:
        self._rsvp = rsvp

    async def ensure_none(self, player_profile_id: UUID, trainer_ids: Sequence[UUID]) -> None:
        if not trainer_ids:
            return
        try:
            async with timeout(_RSVP_TIMEOUT_SECONDS):
                blocked = await self._rsvp.has_future_paid_commitments(
                    player_profile_id=player_profile_id, trainer_ids=trainer_ids
                )
        except TimeoutError as exc:
            raise DomainError(ErrorCode.NOT_AVAILABLE, "Booking service did not respond.") from exc
        if blocked:
            raise DomainError(ErrorCode.ACTIVE_COMMITMENTS, "A paid booking blocks this change.")
```

In `src/services/players.py`:
- delete `_RSVP_TIMEOUT_SECONDS`, the `from asyncio import timeout` import and the `_ensure_no_commitments` method;
- add `from src.services.commitments import CommitmentGuard`;
- in `__init__` replace `self._rsvp = rsvp` with `self._commitments = CommitmentGuard(rsvp)` (keep the `rsvp` parameter so `ServiceBuilder` is unchanged);
- in `delete` replace `await self._ensure_no_commitments(player_id, sorted(checked))` with `await self._commitments.ensure_none(player_id, sorted(checked))`.

**Step 4: Run test to verify it passes**

Run: `uv run pytest tests/integration/test_player_service.py -q`
Expected: PASS (all previously passing tests)

**Step 5: Commit**

```bash
git add src/services/commitments.py src/services/players.py tests/integration/test_player_service.py
git commit -m "refactor(players): extract CommitmentGuard shared by parent and trainer unlink (TASK-002)"
```

---

### Task 4: `TrainerPlayersService.end_link`

**Files:**
- Modify: `src/repositories/players.py` (add `get_profile`)
- Create: `src/services/trainer_players.py`
- Modify: `src/services/factory.py` (add `trainer_players()`)
- Test: `tests/integration/test_trainer_players_service.py` (create)

Behaviour is fixed by the spec (steps 1-5 of the endpoint). Phases: (1) short read transaction, (2) RSVP check with no connection held, (3) locking transaction, (4) cache invalidation after commit.

**Step 1: Write the failing tests**

`tests/integration/test_trainer_players_service.py`:

```python
from uuid import uuid4

from pytest import fixture, mark, raises
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.errors import DomainError, ErrorCode
from src.core.security import PasswordHasher
from src.models.audit import AuditLog
from src.models.enums import LinkStatus, Role
from src.models.identity import User
from src.models.profiles import PlayerProfile, TrainerPlayerLink
from src.services.factory import ServiceBuilder
from src.services.principal_cache import PrincipalCache, PrincipalState
from tests.fakes.clock import FrozenClock
from tests.fakes.rsvp import FakeRsvpGateway
from tests.helpers import (
    create_player_profile,
    create_trainer,
    create_user,
    link_player,
    read,
)

pytestmark = mark.integration


@fixture
async def trainer(db_session: AsyncSession, hasher: PasswordHasher) -> User:
    return await create_trainer(db_session, hasher)


@fixture
async def other_trainer(db_session: AsyncSession, hasher: PasswordHasher) -> User:
    return await create_trainer(db_session, hasher, email="t2@example.com", slug="other")


@fixture
async def parent(db_session: AsyncSession, hasher: PasswordHasher) -> User:
    return await create_user(db_session, hasher, email="parent@example.com")


@fixture
async def kid(db_session: AsyncSession, parent: User) -> PlayerProfile:
    return await create_player_profile(db_session, parent, display_name="Kid", is_dependent=True)


async def test__end_link__deactivates_only_this_trainers_link_and_audits(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    trainer: User,
    other_trainer: User,
    kid: PlayerProfile,
    clock: FrozenClock,
) -> None:
    await link_player(db_session, trainer, kid, linked_at=clock.now())
    await link_player(db_session, other_trainer, kid, linked_at=clock.now())
    trainer_id, other_id, kid_id = trainer.id, other_trainer.id, kid.id

    await builder.trainer_players().end_link(trainer_id=trainer_id, player_profile_id=kid_id)

    async def query(session: AsyncSession) -> tuple[dict[object, LinkStatus], list[AuditLog]]:
        links = (await session.execute(select(TrainerPlayerLink))).scalars().all()
        audits = (await session.execute(select(AuditLog))).scalars().all()
        return {link.trainer_id: link.status for link in links}, list(audits)

    statuses, audits = await read(db_session, query)
    assert statuses == {trainer_id: LinkStatus.INACTIVE, other_id: LinkStatus.ACTIVE}
    assert [(a.action, a.actor_user_id, a.target_id, a.metadata_) for a in audits] == [
        (
            "trainer_link.ended",
            trainer_id,
            kid_id,
            {"initiator": "trainer", "actor_role": Role.TRAINER.value, "trainer_id": str(trainer_id)},
        )
    ]


async def test__end_link__unknown_or_foreign_profile_is_not_found(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    trainer: User,
    other_trainer: User,
    kid: PlayerProfile,
    clock: FrozenClock,
) -> None:
    await link_player(db_session, other_trainer, kid, linked_at=clock.now())
    trainer_id, kid_id = trainer.id, kid.id

    with raises(DomainError) as foreign:
        await builder.trainer_players().end_link(trainer_id=trainer_id, player_profile_id=kid_id)
    with raises(DomainError) as unknown:
        await builder.trainer_players().end_link(trainer_id=trainer_id, player_profile_id=uuid4())

    assert foreign.value.code is ErrorCode.NOT_FOUND
    assert unknown.value.code is ErrorCode.NOT_FOUND


async def test__end_link__already_inactive_is_idempotent_and_writes_nothing(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    trainer: User,
    kid: PlayerProfile,
    rsvp: FakeRsvpGateway,
    clock: FrozenClock,
) -> None:
    await link_player(
        db_session, trainer, kid, status=LinkStatus.INACTIVE, linked_at=clock.now()
    )

    await builder.trainer_players().end_link(trainer_id=trainer.id, player_profile_id=kid.id)

    async def audit_count(session: AsyncSession) -> int:
        return len((await session.execute(select(AuditLog))).scalars().all())

    assert await read(db_session, audit_count) == 0
    assert rsvp.calls == []


async def test__end_link__future_paid_rsvp_blocks_and_changes_nothing(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    trainer: User,
    kid: PlayerProfile,
    rsvp: FakeRsvpGateway,
    clock: FrozenClock,
) -> None:
    await link_player(db_session, trainer, kid, linked_at=clock.now())
    rsvp.blocked.add((kid.id, trainer.id))
    trainer_id, kid_id = trainer.id, kid.id

    with raises(DomainError) as raised:
        await builder.trainer_players().end_link(trainer_id=trainer_id, player_profile_id=kid_id)

    async def statuses(session: AsyncSession) -> list[LinkStatus]:
        return list((await session.execute(select(TrainerPlayerLink.status))).scalars())

    assert raised.value.code is ErrorCode.ACTIVE_COMMITMENTS
    assert await read(db_session, statuses) == [LinkStatus.ACTIVE]
    assert rsvp.calls == [(kid_id, (trainer_id,))]


async def test__end_link__invalidates_principal_cache_of_owner_and_child_login(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    hasher: PasswordHasher,
    trainer: User,
    parent: User,
    clock: FrozenClock,
    service_deps_cache: PrincipalCache,
) -> None:
    child = await create_user(db_session, hasher, email="child@example.com", username="kid1")
    profile = await create_player_profile(
        db_session, parent, is_dependent=True, login_user=child
    )
    await link_player(db_session, trainer, profile, linked_at=clock.now())
    state = PrincipalState(
        role=Role.PLAYER,
        status=child.status,
        must_change_password=False,
        email_verified=False,
        context_valid=True,
    )
    generations = {}
    for user in (parent, child):
        generations[user.id] = await service_deps_cache.generation(user.id)
        await service_deps_cache.set(user.id, trainer.id, state, generation=generations[user.id])
    owner_id, child_id = parent.id, child.id

    await builder.trainer_players().end_link(trainer_id=trainer.id, player_profile_id=profile.id)

    assert await service_deps_cache.get(owner_id, trainer.id) is None
    assert await service_deps_cache.get(child_id, trainer.id) is None
```

The last test needs a `service_deps_cache` fixture. Add it at the top of this test module (not to `conftest.py`), reading the `PrincipalCache` constructor in `src/services/principal_cache.py` and the `settings`/`redis` fixtures:

```python
@fixture
def service_deps_cache(redis: FakeAsyncRedis, settings: Settings) -> PrincipalCache:
    return PrincipalCache(redis, ttl_seconds=settings.principal_cache_ttl_seconds)
```

(imports: `FakeAsyncRedis` from `fakeredis`, `Settings` from `src.core.config`). Verify `PrincipalState` field names against `src/services/principal_cache.py` and adjust the literal if they differ. Tests must touch `db_session` only through `begin()` or `read()` (project rule in `tests/conftest.py`); capture ids into locals before a call that may roll back.

**Step 2: Run test to verify it fails**

Run: `uv run pytest tests/integration/test_trainer_players_service.py -q`
Expected: FAIL with `AttributeError: 'ServiceBuilder' object has no attribute 'trainer_players'`.

**Step 3: Write minimal implementation**

`src/repositories/players.py`, add to `PlayerRepository`:

```python
    async def get_profile(self, player_id: UUID) -> PlayerProfile | None:
        return await self._session.get(PlayerProfile, player_id)
```

`src/services/trainer_players.py`:

```python
from uuid import UUID

from src.core.context import RequestContext
from src.core.errors import DomainError, ErrorCode
from src.db.session import UnitOfWork
from src.models.enums import LinkStatus, Role
from src.repositories.players import PlayerRepository
from src.services.audit import AuditService
from src.services.commitments import CommitmentGuard
from src.services.principal_cache import PrincipalCache

_AUDIT_LINK_ENDED = "trainer_link.ended"


class TrainerPlayersService:
    """Trainer-side actions on the trainer-player graph (TASK-002 OI-02.1)."""

    def __init__(
        self,
        *,
        uow: UnitOfWork,
        players: PlayerRepository,
        commitments: CommitmentGuard,
        audit: AuditService,
        principal_cache: PrincipalCache,
    ) -> None:
        self._uow = uow
        self._players = players
        self._commitments = commitments
        self._audit = audit
        self._cache = principal_cache

    async def end_link(
        self,
        *,
        trainer_id: UUID,
        player_profile_id: UUID,
        act_user_id: UUID | None = None,
        ctx: RequestContext | None = None,
    ) -> None:
        """Idempotent. The RSVP call runs with no transaction open (decision P2-D6).

        A booking made on the RSVP side after the check is the same check-then-act gap as the parent
        unlink; Epic-02 must close it on its side.
        """
        async with self._uow.begin():
            link = await self._players.get_link(trainer_id, player_profile_id)
            if link is None:
                raise DomainError(ErrorCode.NOT_FOUND, "Not found.")
            if link.status is LinkStatus.INACTIVE:
                return
        await self._commitments.ensure_none(player_profile_id, [trainer_id])
        async with self._uow.begin():
            link = await self._players.get_link(trainer_id, player_profile_id, for_update=True)
            if link is None or link.status is LinkStatus.INACTIVE:
                return  # lost a race with another unlink: the end state is the requested one
            profile = await self._players.get_profile(player_profile_id)
            if profile is None:
                raise DomainError(ErrorCode.NOT_FOUND, "Not found.")
            link.status = LinkStatus.INACTIVE
            self._audit.record(
                _AUDIT_LINK_ENDED,
                actor_user_id=trainer_id,
                act_user_id=act_user_id,
                target_type="player_profile",
                target_id=player_profile_id,
                metadata={
                    "initiator": "trainer",
                    "actor_role": Role.TRAINER.value,
                    "trainer_id": str(trainer_id),
                },
                ctx=ctx,
            )
            affected = [
                user_id
                for user_id in (profile.owner_user_id, profile.login_user_id)
                if user_id is not None
            ]
        for user_id in affected:
            await self._cache.invalidate(user_id)
```

Note: a `return` inside `async with self._uow.begin()` commits an empty transaction, which is fine.

`src/services/factory.py`, add import `from src.services.commitments import CommitmentGuard`, `from src.services.trainer_players import TrainerPlayersService`, and the method:

```python
    def trainer_players(self) -> TrainerPlayersService:
        return TrainerPlayersService(
            uow=self._uow(),
            players=PlayerRepository(self._session),
            commitments=CommitmentGuard(self._deps.rsvp),
            audit=self._audit(),
            principal_cache=self._cache(),
        )
```

**Step 4: Run test to verify it passes**

Run: `uv run pytest tests/integration/test_trainer_players_service.py tests/integration/test_player_service.py -q`
Expected: PASS

**Step 5: Commit**

```bash
git add src/repositories/players.py src/services/trainer_players.py src/services/factory.py tests/integration/test_trainer_players_service.py
git commit -m "feat(trainer): add TrainerPlayersService.end_link with commitment check and audit (TASK-002)"
```

---

### Task 5: `DELETE /trainer/players/{player_id}` route

**Files:**
- Create: `src/api/v1/trainer/__init__.py` (empty)
- Create: `src/api/v1/trainer/routes.py`
- Modify: `src/api/v1/router.py`
- Modify: `src/api/providers.py` (add `get_trainer_players_service`)
- Test: `tests/e2e/test_trainer_players_routes.py` (create)

**Step 1: Write the failing tests**

Use the e2e `client` fixture and `login` helper from `tests/e2e/conftest.py`. A trainer logs in with `create_trainer` credentials (`trainer@example.com`, `STRONG_PASSWORD`), and the token carries `trainer_id == user id`.

```python
from http import HTTPStatus

from httpx import AsyncClient
from pytest import mark
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.errors import ErrorCode
from src.core.security import PasswordHasher
from src.models.audit import AuditLog
from src.models.enums import LinkStatus, Role
from src.models.profiles import TrainerPlayerLink
from tests.e2e.conftest import bearer, login
from tests.fakes.clock import FrozenClock
from tests.fakes.rsvp import FakeRsvpGateway
from tests.helpers import create_player_profile, create_trainer, create_user, link_player, read

pytestmark = mark.integration

_URL = "/api/v1/trainer/players/{player_id}"


async def test__end_player_link__204_then_link_inactive_and_audit_written(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, clock: FrozenClock
) -> None:
    trainer = await create_trainer(db_session, hasher)
    parent = await create_user(db_session, hasher, email="parent@example.com")
    kid = await create_player_profile(db_session, parent, is_dependent=True)
    await link_player(db_session, trainer, kid, linked_at=clock.now())
    tokens = await login(client, "trainer@example.com")

    response = await client.delete(
        _URL.format(player_id=kid.id), headers=bearer(tokens["access_token"])
    )

    async def state(session: AsyncSession) -> tuple[list[LinkStatus], list[str]]:
        statuses = list((await session.execute(select(TrainerPlayerLink.status))).scalars())
        actions = list((await session.execute(select(AuditLog.action))).scalars())
        return statuses, actions

    assert response.status_code == HTTPStatus.NO_CONTENT
    assert response.content == b""
    statuses, actions = await read(db_session, state)
    assert statuses == [LinkStatus.INACTIVE]
    assert "trainer_link.ended" in actions


async def test__end_player_link__second_call_is_204(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, clock: FrozenClock
) -> None:
    trainer = await create_trainer(db_session, hasher)
    parent = await create_user(db_session, hasher, email="parent@example.com")
    kid = await create_player_profile(db_session, parent, is_dependent=True)
    await link_player(db_session, trainer, kid, linked_at=clock.now())
    headers = bearer((await login(client, "trainer@example.com"))["access_token"])

    first = await client.delete(_URL.format(player_id=kid.id), headers=headers)
    second = await client.delete(_URL.format(player_id=kid.id), headers=headers)

    assert (first.status_code, second.status_code) == (HTTPStatus.NO_CONTENT, HTTPStatus.NO_CONTENT)


async def test__end_player_link__foreign_tenant_profile_is_404_envelope(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, clock: FrozenClock
) -> None:
    await create_trainer(db_session, hasher)
    other = await create_trainer(db_session, hasher, email="t2@example.com", slug="other")
    parent = await create_user(db_session, hasher, email="parent@example.com")
    kid = await create_player_profile(db_session, parent, is_dependent=True)
    await link_player(db_session, other, kid, linked_at=clock.now())
    tokens = await login(client, "trainer@example.com")

    response = await client.delete(
        _URL.format(player_id=kid.id), headers=bearer(tokens["access_token"])
    )

    assert response.status_code == HTTPStatus.NOT_FOUND
    assert response.json()["error_code"] == ErrorCode.NOT_FOUND


async def test__end_player_link__active_commitment_is_409(
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    clock: FrozenClock,
    rsvp: FakeRsvpGateway,
) -> None:
    trainer = await create_trainer(db_session, hasher)
    parent = await create_user(db_session, hasher, email="parent@example.com")
    kid = await create_player_profile(db_session, parent, is_dependent=True)
    await link_player(db_session, trainer, kid, linked_at=clock.now())
    rsvp.blocked.add((kid.id, trainer.id))
    tokens = await login(client, "trainer@example.com")

    response = await client.delete(
        _URL.format(player_id=kid.id), headers=bearer(tokens["access_token"])
    )

    assert response.status_code == HTTPStatus.CONFLICT
    assert response.json()["error_code"] == ErrorCode.ACTIVE_COMMITMENTS


@mark.parametrize(
    ("email", "role"),
    [("parent@example.com", Role.PLAYER), ("coach@example.com", Role.COACH)],
)
async def test__end_player_link__non_trainer_role_is_403(
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    clock: FrozenClock,
    email: str,
    role: Role,
) -> None:
    await create_user(db_session, hasher, email=email, role=role)
    tokens = await login(client, email)

    response = await client.delete(
        _URL.format(player_id="00000000-0000-7000-8000-000000000000"),
        headers=bearer(tokens["access_token"]),
    )

    assert response.status_code == HTTPStatus.FORBIDDEN
    assert response.json()["error_code"] == ErrorCode.FORBIDDEN


async def test__end_player_link__without_token_is_401(client: AsyncClient) -> None:
    response = await client.delete(
        _URL.format(player_id="00000000-0000-7000-8000-000000000000")
    )

    assert response.status_code == HTTPStatus.UNAUTHORIZED
```

Before running, check that `login` works for a `Role.COACH` user without a coach profile (default tenant may be `None`; a coach token without `trainer_id` is still a valid token for the role check). If login rejects it, drop the coach row from the parametrization and keep `PLAYER`; the role check is the same code path.

**Step 2: Run test to verify it fails**

Run: `uv run pytest tests/e2e/test_trainer_players_routes.py -q`
Expected: FAIL, responses are `404`/`405` because the route does not exist.

**Step 3: Write minimal implementation**

`src/api/providers.py`, add:

```python
from src.services.trainer_players import TrainerPlayersService


async def get_trainer_players_service(builder: BuilderDep) -> TrainerPlayersService:
    return builder.trainer_players()
```

`src/api/v1/trainer/routes.py`:

```python
from http import HTTPStatus
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Response

from src.api.deps import (
    Principal,
    RequestContextDep,
    TenantScope,
    require_role,
    require_tenant_scope,
)
from src.api.providers import get_trainer_players_service
from src.api.v1.common.responses import error_responses
from src.core.errors import ErrorCode
from src.models.enums import Role
from src.services.trainer_players import TrainerPlayersService

router = APIRouter(prefix="/trainer", tags=["trainer"])


@router.delete(
    "/players/{player_id}",
    status_code=HTTPStatus.NO_CONTENT,
    response_class=Response,
    summary="End the trainer's link with a player",
    operation_id="trainer_end_player_link",
    responses=error_responses(
        ErrorCode.UNAUTHENTICATED,
        ErrorCode.FORBIDDEN,
        ErrorCode.NOT_FOUND,
        ErrorCode.ACTIVE_COMMITMENTS,
        ErrorCode.NOT_AVAILABLE,
    ),
)
async def end_player_link(
    player_id: UUID,
    principal: Annotated[Principal, Depends(require_role(Role.TRAINER))],
    scope: Annotated[TenantScope, Depends(require_tenant_scope)],
    ctx: RequestContextDep,
    service: Annotated[TrainerPlayersService, Depends(get_trainer_players_service)],
) -> Response:
    await service.end_link(
        trainer_id=scope.trainer_id,
        player_profile_id=player_id,
        act_user_id=principal.act,
        ctx=ctx,
    )
    return Response(status_code=HTTPStatus.NO_CONTENT)
```

`src/api/v1/router.py`:

```python
from src.api.v1.trainer.routes import router as trainer_router
...
api_router.include_router(trainer_router)
```

Dependency ordering note: `require_role(...)` and `require_tenant_scope` both depend on `get_gated_principal`; FastAPI caches it per request, so the principal is loaded once. A non-trainer gets `403 FORBIDDEN` from `require_role` before `require_tenant_scope` could turn it into a `404`, as long as `principal` is declared before `scope` in the signature (dependency resolution order follows declaration order). Keep that order.

**Step 4: Run test to verify it passes**

Run: `uv run pytest tests/e2e/test_trainer_players_routes.py -q`
Expected: PASS

**Step 5: Commit**

```bash
git add src/api/v1/trainer src/api/v1/router.py src/api/providers.py tests/e2e/test_trainer_players_routes.py
git commit -m "feat(trainer): add DELETE /trainer/players/{player_id} (TASK-002 OI-02.1)"
```

---

### Task 6: Tenant occupancy query for the R-02 erase check

The erase endpoint does not exist yet. This task delivers the repository half (counts and the single redeemable predicate) so the P3 admin plan only wires it. No `FOR SHARE` change is made here because the redemption paths do not exist.

**Files:**
- Modify: `src/repositories/tenancy.py` (add `TrainerOccupancy`, `redeemable_share_link_clause`, `TenancyRepository.trainer_occupancy`)
- Test: `tests/integration/test_tenancy.py` (append; read the file first for fixtures)

Redeemable predicate (from architecture R-02, same predicate redemption must reuse): `is_active AND (expires_at IS NULL OR expires_at > :now) AND (max_uses IS NULL OR use_count < max_uses)`. `now` is a parameter taken from `Clock`, never SQL `now()`.

**Step 1: Write the failing test**

```python
async def test__trainer_occupancy__counts_active_links_coaches_and_redeemable_share_links(
    db_session: AsyncSession, hasher: PasswordHasher, clock: FrozenClock
) -> None:
    trainer = await create_trainer(db_session, hasher)
    parent = await create_user(db_session, hasher, email="parent@example.com")
    first = await create_player_profile(db_session, parent, display_name="A", is_dependent=True)
    second = await create_player_profile(db_session, parent, display_name="B", is_dependent=True)
    await link_player(db_session, trainer, first, linked_at=clock.now())
    await link_player(db_session, trainer, second, status=LinkStatus.INACTIVE, linked_at=clock.now())
    await create_coach(db_session, hasher, trainer)
    await create_coach(db_session, hasher, trainer, email="old@example.com", is_active=False)
    await create_share_link(db_session, trainer)  # static, redeemable
    await create_share_link(db_session, trainer, is_active=False)
    await create_share_link(
        db_session, trainer, kind=ShareLinkKind.COACH_UNIQUE, expires_at=at(clock.now(), days=-1)
    )
    await create_share_link(
        db_session, trainer, kind=ShareLinkKind.COACH_UNIQUE, use_count=1
    )  # exhausted (max_uses=1)

    async def query(session: AsyncSession) -> TrainerOccupancy:
        return await TenancyRepository(session).trainer_occupancy(trainer.id, now=clock.now())

    occupancy = await read(db_session, query)

    assert occupancy == TrainerOccupancy(active_player_links=1, active_coaches=1, active_share_links=1)
    assert occupancy.is_empty is False
```

Add a second test: a trainer with nothing returns `TrainerOccupancy(0, 0, 0)` and `is_empty is True`; and `as_error_details()` returns `{"active_player_links": "1", "active_coaches": "1", "active_share_links": "1"}` for the first case (the envelope's `Mapping[str, str]` form, counts only).

**Step 2: Run test to verify it fails**

Run: `uv run pytest tests/integration/test_tenancy.py -q -k occupancy`
Expected: FAIL with `ImportError: cannot import name 'TrainerOccupancy'`.

**Step 3: Write minimal implementation**

In `src/repositories/tenancy.py` add imports `datetime`, `ShareLink`, and:

```python
@dataclass(frozen=True)
class TrainerOccupancy:
    active_player_links: int
    active_coaches: int
    active_share_links: int

    @property
    def is_empty(self) -> bool:
        return not (self.active_player_links or self.active_coaches or self.active_share_links)

    def as_error_details(self) -> dict[str, str]:
        """Counts only: no player or coach ids or names (GDPR)."""
        return {
            "active_player_links": str(self.active_player_links),
            "active_coaches": str(self.active_coaches),
            "active_share_links": str(self.active_share_links),
        }


def redeemable_share_link_clause(now: datetime) -> ColumnElement[bool]:
    """The one definition of "can still be redeemed". Redemption and erasure must both use it."""
    return and_(
        ShareLink.is_active.is_(True),
        or_(ShareLink.expires_at.is_(None), ShareLink.expires_at > now),
        or_(ShareLink.max_uses.is_(None), ShareLink.use_count < ShareLink.max_uses),
    )
```

and on `TenancyRepository`:

```python
    async def trainer_occupancy(self, trainer_id: UUID, *, now: datetime) -> TrainerOccupancy:
        """Three counts in one statement (TASK-002 R-02). Call after locking the trainer row."""
        links = (
            select(func.count())
            .select_from(TrainerPlayerLink)
            .where(
                TrainerPlayerLink.trainer_id == trainer_id,
                TrainerPlayerLink.status == LinkStatus.ACTIVE,
            )
            .scalar_subquery()
        )
        coaches = (
            select(func.count())
            .select_from(CoachProfile)
            .where(CoachProfile.trainer_id == trainer_id, CoachProfile.is_active.is_(True))
            .scalar_subquery()
        )
        share_links = (
            select(func.count())
            .select_from(ShareLink)
            .where(ShareLink.trainer_id == trainer_id, redeemable_share_link_clause(now))
            .scalar_subquery()
        )
        row = (await self._session.execute(select(links, coaches, share_links))).one()
        return TrainerOccupancy(*row)
```

Imports to add at the top: `from datetime import datetime`, `ShareLink` in the `src.models.profiles` import.

**Step 4: Run test to verify it passes**

Run: `uv run pytest tests/integration/test_tenancy.py -q`
Expected: PASS

**Step 5: Commit**

```bash
git add src/repositories/tenancy.py tests/integration/test_tenancy.py
git commit -m "feat(tenancy): add trainer occupancy counts and redeemable share-link predicate (TASK-002 R-02)"
```

---

### Task 7: Full verification and DoD

**Files:** none (verification only). Read `.claude/DOD.md` first.

**Step 1: Lint, types, tests**

Run:
```bash
uv run ruff check . && uv run ruff format --check .
uv run mypy src tests
uv run pytest -q
```
Expected: all green. Test count rises from 233 by the new tests. Docker must be running for `integration`-marked tests.

**Step 2: Check the OpenAPI contract**

Build the app with a prepared `AppState` (as in `tests/e2e/conftest.py`) in a throwaway script under the scratchpad (not in the repo), call `app.openapi()`, and confirm `/api/v1/trainer/players/{player_id}` has only `delete` with `204` and `responses` `401, 403, 404, 409, 502`.

**Step 3: Sync docs (project rule: do not duplicate, reference)**

- `specs/api-designer-spec.md` Open Items line says "39 codes; 41 after TASK-002 adds ...". Change to "41 codes (TASK-002 added `TENANT_NOT_EMPTY` and `TARGET_NOT_ACTIVE`)".
- `specs/api-designer-spec.md` endpoint snippet shows `TrainerPlayersController` and `get_tenant_principal`. Replace the snippet's dependencies with the implemented ones (`require_role(Role.TRAINER)`, `require_tenant_scope`, `TrainerPlayersService`) so the spec matches the code.
- `specs/architect-architecture.md` OI-02.1 placement line: drop `TrainerPlayersController`.

**Step 4: Commit**

```bash
git add specs/
git commit -m "docs(specs): align TASK-002 trainer link-end snippet and error count with code"
```

---

## Deferred acceptance items (must be copied into the P3/P4 plans)

These cannot be built or tested on the current code. Each is a hard acceptance criterion for the plan that creates the host code.

| Item | Rule | Host plan | Acceptance |
|:---|:---|:---|:---|
| R-01 routes | `POST /me/players`, `POST /me/players/{id}/login`, `POST /me/approvals/{id}/approve\|deny` use `require_role(Role.PLAYER)` | P2 route wiring / P4 | One e2e `403 FORBIDDEN` per route for a direct super_admin token; one success through an impersonated token that asserts the audit row. Note: `/me/players` routes are not wired yet although `PlayerService` exists. |
| R-02 erase | `AdminService.erase`: `404` -> `403` -> `ALREADY_ERASED` -> trainer only `TENANT_NOT_EMPTY` using `trainer_occupancy` (Task 6) after `UsersRepository.get_for_update` | P3 | Erase with and without active links; `details` has counts only. Concurrency test: erase racing a share-link redemption. |
| R-02 locks | Every occupancy-creating path (redeem player/coach, create share link, add trainer to a dependent, coach activation) takes `SELECT ... FOR SHARE` on the trainer `users` row and requires `status=active`. `PlayerService.create` already adds links to a dependent today, so that path needs the lock when erase lands. | P3 (redemption: P2 gap G-xx) | See architecture R-02 steps 1-4. |
| R-03 | Approval expiry by time, `_assert_pending_and_not_expired`, commit-then-raise, `GET` filter, sweeper | P4 | Boundary tests with `FrozenClock` at `expires_at - 1 s`, `== expires_at`, `+ 1 s`; 10-way parallel approve yields one effect. |
| R-04 | `ImpersonationService.start` rejects non-active target with `409 TARGET_NOT_ACTIVE` after the `CANNOT_IMPERSONATE_ADMIN` check | P3 | Pending, inactive, deleted and active targets. Also remove the `act is not None -> 401` fail-closed branch in `get_principal` only in that plan, with the per-request audit. |

## Open points for the user

1. `ACTIVE_COMMITMENTS.details` = count only (spec) needs `RsvpGateway` to return a count. The current port returns `bool`. This plan keeps `bool` and sends no `details`. Decide: change the port in Epic-02 later, or drop the `details` sentence from the spec.
2. OI-02.2 (a link blocked by a commitment still blocks trainer erasure) is unchanged and needs an Epic-02 policy.
3. The spec snippet for the endpoint names a controller layer that the repository does not have. Task 7 aligns the spec to the code. Say so if you prefer to add a controller layer project-wide instead.
