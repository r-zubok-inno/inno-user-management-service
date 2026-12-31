# Epic-01 Partial Criteria Implementation Plan

**Task:** TASK-001

> **For Claude:** Use `git-worktrees` to create isolated workspace, then implement with `coder` skill.

**Goal:** Close the 12 partial Epic-01 acceptance criteria (74/86 to 86/86), following the source spec literally.

**Architecture:** Existing layering (routes, services, repositories, models). Three small contract fixes, one pure-function move, an avatar route change, an S3 `ObjectStorage` adapter, and a minimal local commerce slice (events, RSVP bookings, payment methods) with adapters behind the existing `PurchaseGateway` / `RsvpGateway` ports.

**Tech Stack:** Python 3.14, FastAPI, SQLAlchemy 2.1 async, Alembic, Pydantic 2, boto3, pytest + testcontainers (Postgres 16, LocalStack 4.9).

**Source spec:** `/home/r_zubok/work/courses/python-accelerator/Task/Epics/Epic-01_User_Management_Authentication_SPEC.md` (section 9; `01.05#4` means the 4th checkbox of US-01.05). All other paths below are relative to the repository root.

---

## Coverage

| Criterion | Task |
|:---|:---|
| 01.03#4 fallback `source=admin` | 1 |
| 01.02#5 link only listed profiles | 2 |
| 01.04#3 blocking rsvp ids | 3 |
| 01.09#4 event timezone, 01.10#2 `check_conflict` in service | 4 |
| 01.10#1 404 for every other caller | 5 |
| 01.11#3 `PUT /me/avatar` | 6 |
| 01.11#3, 01.14#2 S3 adapter | 7 |
| 01.06#3 events + RSVP | 8, 9, 11 |
| 01.05#1 purchase returns 202 | 11 |
| 01.05#4 approve succeeds | 10, 12 |
| 01.06#4 payment methods, child 403 | 8, 13 |

## Decisions and assumptions (read before coding)

| # | Decision | Alternative / risk |
|:--|:---|:---|
| A1 | 01.02#5: a signed-in player with dependents **must** send `player_profile_ids` (else 422). Listed ids may be the own profile or a dependent. Without dependents the field may be omitted and the own profile is linked. | Reverses P2-D11/P2-D15. A parent who lists only children gets **no trainer context** for that trainer (tenant validity still needs a link on the own profile). Include the own profile id to get one. |
| A2 | 01.03#4: `PARENT` stays readable for old rows; new writes use `admin`. | A rewrite of history is not needed and keeps the migration additive. |
| A3 | 01.09#4: stored windows are wall clock in the **profile** zone; the event arrives as aware datetimes in the **event** zone; both are compared as instants. | The other reading ("window wall clock is read in the event zone, profile zone ignored") gives wrong answers for a remote profile. Confirm if the grader expects it. |
| A4 | 01.10#1: **anonymous and invalid tokens also get 404** on this one route. | An admin with an expired access token sees 404, not 401, so the client gets no refresh signal. To keep 401, hide only status 403 in `HiddenRoute`. The trainer route `/trainer/coaches/{id}/availability` is unchanged (still 403 for wrong roles). |
| A5 | The RSVP call is the purchase endpoint (spec section 11): `POST /api/v1/events/{event_id}/rsvp`. | No separate `/purchases`. |
| A6 | `POST /trainer/events` is added: without it no event can exist. | Minimal Epic-02 slice; Epic-02 will replace it. |
| A7 | The local adapter is a **ledger stand-in: no money moves**. Wired only when `ENVIRONMENT != production`; production keeps the refusing stubs. | A free approval in production would be a financial defect. |
| A8 | Token purchase with `token_spend_requires_approval=false` books directly (201), per 01.05#3. | 01.05#1 says "any purchase" returns 202; #3 is the more specific rule. |
| A9 | No RSVP cancel endpoint: a player with a future paid RSVP cannot be unlinked until the event starts. | Cancellation belongs to Epic-02. |

**Breaking API changes:** `POST /me/avatar/upload-url` is removed (now `PUT /me/avatar`), `object_key` becomes `avatar_key` for avatars, signed-in parents must send `player_profile_ids`, admin coach availability returns 404 instead of 401/403.

## Rules for every task

- Run tests with `uv run pytest <path> -q`. Integration and e2e tests need Docker.
- Before each code commit run `/verify`, then `uv run ruff check . && uv run ruff format --check . && uv run mypy .`.
- Commit messages end with `Co-Authored-By: Claude Sonnet 5.6 <noreply@anthropic.com>`.
- A new route needs, in the same commit: a row in `tests/e2e/test_permission_matrix.py`, `error_responses(...)`, and an entry in `src/api/openapi_examples.py::EXAMPLES` for each new JSON body. Existing tests fail otherwise.

**Baseline (before Task 1):** `uv run pytest -q` must pass. Record the count.

---

### Task 1: Dependent link fallback `source=admin` (01.03#4)

**Files:**
- Modify: `src/models/enums.py` (`LinkSource`), `src/services/players.py:306-308`
- Create: `src/db/migrations/versions/0008_link_source_admin.py`
- Test: `tests/e2e/test_me_players.py` (`test__me_players__link_source_follows_the_parents_own_link`, line ~565)

**Step 1: Change the test.** Parametrize over `[LinkSource.SHARE_LINK, LinkSource.ADMIN]` and update the expected fallback value in that test to `ADMIN`.

**Step 2:** `uv run pytest tests/e2e/test_me_players.py -k link_source -q`. Expected: FAIL, `AttributeError: ADMIN`.

**Step 3: Implement.**

```python
class LinkSource(StrEnum):
    SHARE_LINK = "share_link"
    PARENT = "parent"  # read only: rows written before 0008
    ADMIN = "admin"
```

```python
def _inherited_source(share_link_id: UUID | None) -> LinkSource:
    """Source of the parent's own link where known, else admin (01.03#4)."""
    return LinkSource.SHARE_LINK if share_link_id else LinkSource.ADMIN
```

```python
"""allow trainer_player_links.source = 'admin'

Revision ID: 0008
Revises: 0007
"""

from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None

_NAME = "ck_trainer_player_links_source"


def upgrade() -> None:
    op.drop_constraint(op.f(_NAME), "trainer_player_links", type_="check")
    op.create_check_constraint(
        op.f(_NAME), "trainer_player_links", "source IN ('share_link','parent','admin')"
    )


def downgrade() -> None:
    op.execute("UPDATE trainer_player_links SET source = 'parent' WHERE source = 'admin'")
    op.drop_constraint(op.f(_NAME), "trainer_player_links", type_="check")
    op.create_check_constraint(
        op.f(_NAME), "trainer_player_links", "source IN ('share_link','parent')"
    )
```

In `src/api/openapi_examples.py` change `_LINK["source"]` to `"admin"`.

**Step 4:** `uv run pytest tests/e2e/test_me_players.py tests/integration/test_player_service.py tests/integration/test_migrations.py -q`. Expected: PASS (fix any other assertion that expects `parent` for a newly created link).

**Step 5:** `git commit -m "feat(players): record admin as the fallback link source (TASK-001 US-01.03)"`

---

### Task 2: Link only the listed profiles (01.02#5)

**Files:**
- Modify: `src/services/registration.py:291-310` (`_profiles_to_link`), `src/repositories/players.py`
- Test: `tests/integration/test_registration_service.py`, `tests/e2e/test_register.py`

**Step 1: Failing tests** (in `test_registration_service.py`).

```python
async def test__redeem__links_only_the_listed_profiles(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    static_link: ShareLink,
    hasher: PasswordHasher,
) -> None:
    parent = await create_user(db_session, hasher, email_verified=True)
    await create_player_profile(db_session, parent)
    child = await create_player_profile(db_session, parent, display_name="Kid", is_dependent=True)

    result = await _redeem(builder.registration(), static_link, parent, (child.id,))

    links = await _rows(db_session, TrainerPlayerLink)
    assert result.linked_player_profile_ids == [child.id]
    assert [link.player_profile_id for link in links] == [child.id]


async def test__redeem__parent_with_dependents_must_list_profiles(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    static_link: ShareLink,
    hasher: PasswordHasher,
) -> None:
    parent = await create_user(db_session, hasher, email_verified=True)
    await create_player_profile(db_session, parent, display_name="Kid", is_dependent=True)

    with raises(DomainError) as refused:
        await _redeem(builder.registration(), static_link, parent)

    assert refused.value.code is ErrorCode.VALIDATION_ERROR
    assert await _rows(db_session, TrainerPlayerLink) == []
```

Update `test__redeem__links_own_and_dependent_profiles_once` to pass `(own.id, child.id)` in both calls.

**Step 2:** `uv run pytest tests/integration/test_registration_service.py -k redeem -q`. Expected: the two new tests FAIL.

**Step 3: Implement.** In `PlayerRepository`:

```python
    async def has_dependents(self, owner_id: UUID) -> bool:
        result = await self._session.execute(
            select(
                exists().where(
                    PlayerProfile.owner_user_id == owner_id,
                    PlayerProfile.is_dependent.is_(True),
                    PlayerProfile.is_active.is_(True),
                )
            )
        )
        return bool(result.scalar_one())

    async def get_owned_profile(self, owner_id: UUID, player_id: UUID) -> PlayerProfile | None:
        """Own profile or a dependent, locked for update."""
        result = await self._session.execute(
            select(PlayerProfile)
            .where(
                PlayerProfile.id == player_id,
                PlayerProfile.owner_user_id == owner_id,
                PlayerProfile.is_active.is_(True),
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        return result.scalar_one_or_none()
```

In `RegistrationService` replace `_profiles_to_link` (import `ErrorDetailData`):

```python
    async def _profiles_to_link(
        self, user: User, player_profile_ids: Sequence[UUID]
    ) -> list[PlayerProfile]:
        """Exactly the listed profiles (01.02#5); without dependents, the own profile."""
        if not player_profile_ids:
            if await self._players.has_dependents(user.id):
                raise DomainError(
                    ErrorCode.VALIDATION_ERROR,
                    "Request validation failed.",
                    details=[ErrorDetailData("player_profile_ids", "Field required", "missing")],
                )
            return [await self._ensure_own_profile(user)]
        profiles: list[PlayerProfile] = []
        for player_id in dict.fromkeys(player_profile_ids):
            profile = await self._players.get_owned_profile(user.id, player_id)
            if profile is None:
                raise _not_found()
            profiles.append(profile)
        return profiles

    async def _ensure_own_profile(self, user: User) -> PlayerProfile:
        own = await self._players.own_profile(user.id)
        if own is not None:
            return own
        profile = await self._users.get_profile(user.id)
        if profile is None:
            raise _not_found()
        return await self._new_own_profile(user.id, f"{profile.first_name} {profile.last_name}")
```

An explicit `[]` is already 422 (`min_length=1` on the schema). Add an e2e test in `test_register.py` for a signed-in parent: `{"player_profile_ids": []}` returns 422, and a foreign id returns 404.

**Step 4:** `uv run pytest tests/integration/test_registration_service.py tests/integration/test_registration_races.py tests/e2e/test_register.py tests/e2e/test_me_contexts.py -q`. Expected: PASS.

**Step 5:** `git commit -m "fix(registration): link only the listed player profiles (TASK-001 US-01.02)"`

---

### Task 3: Return blocking RSVP ids (01.04#3)

**Files:**
- Modify: `src/core/ports.py` (`RsvpGateway`), `src/services/commitments.py`, `src/core/errors.py` (`DomainError.details` type), `src/api/v1/common/schemas.py` (`ErrorResponse.details`), `src/api/errors.py` (local annotation), `src/integrations/stub_gateways.py`, `tests/fakes/rsvp.py`
- Modify tests: `tests/unit/test_stub_gateways.py`, `tests/integration/test_player_service.py:646`, `tests/integration/test_trainer_players_service.py:221`, `tests/e2e/test_me_players.py:379`

**Step 1: Failing test.** At `test_me_players.py:379`:

```python
    details = response.json()["details"]
    assert details == {"count": "1", "rsvp_ids": [str(uuid5(NAMESPACE_OID, f"{kid_id}:{trainer_id}"))]}
```

Use the variables that test already uses for the blocked `(player, trainer)` pair. Update the fake:

```python
    async def future_paid_commitment_ids(
        self, *, player_profile_id: UUID, trainer_ids: Sequence[UUID]
    ) -> Sequence[UUID]:
        self.calls.append((player_profile_id, tuple(trainer_ids)))
        if self.on_call is not None:
            self.on_call()
        if self.delay_seconds:
            await sleep(self.delay_seconds)
        return [
            uuid5(NAMESPACE_OID, f"{player_profile_id}:{trainer_id}")
            for trainer_id in trainer_ids
            if (player_profile_id, trainer_id) in self.blocked
        ]
```

**Step 2:** `uv run pytest tests/e2e/test_me_players.py -q`. Expected: FAIL (method missing).

**Step 3: Implement.** Port:

```python
    async def future_paid_commitment_ids(
        self, *, player_profile_id: UUID, trainer_ids: Sequence[UUID]
    ) -> Sequence[UUID]:
        """Ids of the RSVPs that block removal; empty means none."""
        ...
```

`CommitmentGuard.ensure_none`:

```python
        try:
            async with timeout(_RSVP_TIMEOUT_SECONDS):
                blocking = await self._rsvp.future_paid_commitment_ids(
                    player_profile_id=player_profile_id, trainer_ids=trainer_ids
                )
        except TimeoutError as exc:
            raise DomainError(ErrorCode.NOT_AVAILABLE, "Booking service did not respond.") from exc
        if blocking:
            raise DomainError(
                ErrorCode.ACTIVE_COMMITMENTS,
                "A paid booking blocks this change.",
                details={"count": str(len(blocking)), "rsvp_ids": [str(item) for item in blocking]},
            )
```

Widen both types to `Mapping[str, str | list[str]]` (`DomainError.details`) and `dict[str, str | list[str]]` (`ErrorResponse.details`, `domain_error_response`). The stub returns `[]`. Rename the method in the mocks of the two integration tests and make them return `[]`.

**Step 4:** `uv run pytest tests/unit tests/e2e/test_me_players.py tests/e2e/test_trainer_players_routes.py tests/integration/test_player_service.py tests/integration/test_trainer_players_service.py -q`. Expected: PASS.

**Step 5:** `git commit -m "feat(players): list blocking rsvp ids on ACTIVE_COMMITMENTS (TASK-001 US-01.04)"`

---

### Task 4: `AvailabilityService.check_conflict` in the event zone (01.10#2, 01.09#4)

**Files:**
- Modify: `src/services/availability.py`, `src/core/availability.py` (delete `check_conflict`)
- Test: `tests/unit/test_availability_rules.py`

**Step 1: Failing tests.** Replace every `check_conflict` test with these (keep the `has_overlap` tests).

```python
from datetime import datetime, time
from zoneinfo import ZoneInfo

from pytest import mark, raises

from src.core.availability import Window, has_overlap
from src.services.availability import AvailabilitySchedule, AvailabilityService

_UTC = ZoneInfo("UTC")
_MINSK = ZoneInfo("Europe/Minsk")  # UTC+3 all year
_NEW_YORK = ZoneInfo("America/New_York")  # UTC-5 on the date below
_MONDAY = 0
_WINDOW_16_18 = AvailabilitySchedule("UTC", [Window(_MONDAY, time(16, 0), time(18, 0))])


@mark.parametrize(
    ("start", "end", "conflict"),
    [
        (time(15, 59), time(16, 0), True),
        (time(15, 59), time(16, 1), True),
        (time(16, 0), time(17, 0), False),
        (time(17, 0), time(18, 0), False),
        (time(17, 59), time(18, 1), True),
        (time(18, 0), time(18, 1), True),
    ],
)
def test__check_conflict__minute_boundaries_of_a_16_to_18_window(
    start: time, end: time, conflict: bool
) -> None:
    assert AvailabilityService.check_conflict(_WINDOW_16_18, _at(start), _at(end)) is conflict


@mark.parametrize(
    ("start", "end", "conflict"),
    [
        (time(8, 0), time(10, 0), False),  # 16:00-18:00 in Minsk
        (time(16, 0), time(18, 0), True),  # same wall clock, other instant
    ],
)
def test__check_conflict__event_in_another_zone(start: time, end: time, conflict: bool) -> None:
    schedule = AvailabilitySchedule("Europe/Minsk", _WINDOW_16_18.windows)

    found = AvailabilityService.check_conflict(schedule, _at(start, _NEW_YORK), _at(end, _NEW_YORK))

    assert found is conflict


def test__check_conflict__window_day_follows_the_profile_zone() -> None:
    # Tuesday 01:00-02:00 in Minsk is Monday 17:00-18:00 in New York.
    schedule = AvailabilitySchedule("Europe/Minsk", [Window(1, time(1, 0), time(2, 0))])

    found = AvailabilityService.check_conflict(
        schedule, _at(time(17, 0), _NEW_YORK), _at(time(18, 0), _NEW_YORK)
    )

    assert found is False


def test__check_conflict__adjacent_windows_merge_and_unavailable_wins() -> None:
    schedule = AvailabilitySchedule(
        "UTC",
        [
            Window(_MONDAY, time(10, 0), time(12, 0)),
            Window(_MONDAY, time(12, 0), time(18, 0)),
            Window(_MONDAY, time(13, 0), time(14, 0), is_available=False),
        ],
    )

    assert AvailabilityService.check_conflict(schedule, _at(time(11)), _at(time(13))) is False
    assert AvailabilityService.check_conflict(schedule, _at(time(11)), _at(time(13, 30))) is True


def test__check_conflict__empty_week_conflicts() -> None:
    empty = AvailabilitySchedule("UTC", [])

    assert AvailabilityService.check_conflict(empty, _at(time(16)), _at(time(17))) is True


def test__check_conflict__rejects_empty_and_naive_slots() -> None:
    with raises(ValueError):
        AvailabilityService.check_conflict(_WINDOW_16_18, _at(time(16)), _at(time(16)))
    with raises(ValueError):
        AvailabilityService.check_conflict(
            _WINDOW_16_18, datetime(2026, 12, 14, 16), datetime(2026, 12, 14, 17)
        )


def _at(clock_time: time, zone: ZoneInfo = _UTC) -> datetime:
    return datetime.combine(datetime(2026, 12, 14).date(), clock_time, zone)  # a Monday
```

**Step 2:** `uv run pytest tests/unit/test_availability_rules.py -q`. Expected: ImportError.

**Step 3: Implement** in `src/services/availability.py`, and delete `check_conflict` from `src/core/availability.py` (update its module docstring).

```python
@dataclass(frozen=True)
class AvailabilitySchedule:
    """A subject's weekly windows: wall clock in `timezone`."""

    timezone: str
    windows: Sequence[Window]
```

Inside `AvailabilityService`:

```python
    @staticmethod
    def check_conflict(subject: AvailabilitySchedule, start: datetime, end: datetime) -> bool:
        """FR-042, pure. `start` and `end` are aware, in the event's timezone.

        True when [start, end) overlaps an unavailable window or is not fully covered by
        available ones. Comparison is on instants: windows come from the subject's zone.
        """
        if start.utcoffset() is None or end.utcoffset() is None:
            raise ValueError("start and end must be timezone aware")
        # UTC first: same-zone datetimes compare by wall clock, which is wrong across DST.
        begins, ends = start.astimezone(UTC), end.astimezone(UTC)
        if begins >= ends:
            raise ValueError("start must be before end")
        spans = _spans(subject, begins, ends)
        if any(not free and low < ends and begins < high for low, high, free in spans):
            return True
        covered_until = begins
        for low, high, free in spans:
            if not free:
                continue
            if low > covered_until:
                break
            covered_until = max(covered_until, high)
            if covered_until >= ends:
                return False
        return True
```

Module bottom:

```python
def _spans(
    subject: AvailabilitySchedule, begins: datetime, ends: datetime
) -> list[tuple[datetime, datetime, bool]]:
    """Windows as dated UTC spans around the slot, ordered by start."""
    zone = ZoneInfo(subject.timezone)
    day = begins.astimezone(zone).date() - timedelta(days=1)
    last = ends.astimezone(zone).date() + timedelta(days=1)
    spans: list[tuple[datetime, datetime, bool]] = []
    while day <= last:
        spans.extend(
            (
                datetime.combine(day, window.start_time, zone).astimezone(UTC),
                datetime.combine(day, window.end_time, zone).astimezone(UTC),
                window.is_available,
            )
            for window in subject.windows
            if window.weekday == day.weekday()
        )
        day += timedelta(days=1)
    return sorted(spans)
```

**Step 4:** Same command. Expected: PASS. `grep -rn "core.availability import.*check_conflict" src tests` returns nothing.

**Step 5:** `git commit -m "refactor(availability): move check_conflict into the service, compare across zones (TASK-001)"`

---

### Task 5: 404 for every other caller on admin coach availability (01.10#1)

**Files:**
- Create: `src/api/hidden.py`
- Modify: `src/api/v1/admin/routes.py:111-123`, `src/api/openapi.py`
- Test: `tests/e2e/test_permission_matrix.py`, `tests/e2e/test_availability_routes.py`

**Step 1: Failing test.** In the matrix add a field to `Row` after `headers`: `anonymous: int = HTTPStatus.UNAUTHORIZED`; use `expected = row.anonymous if caller is Caller.ANONYMOUS else getattr(row, caller)`. Change the row:

```python
    Row(
        HTTPMethod.GET,
        f"{_ADMIN}/availability",
        _GONE, _GONE, _GONE, _GONE, _GONE,
        anonymous=_GONE,
    ),
```

Add to `test_availability_routes.py` a case where an admin impersonating a trainer gets 404 on the route (start with `POST /admin/users/{trainer_id}/impersonate`, body `{"reason": "ticket 4711"}`), and one with `Authorization: Bearer not-a-token`.

**Step 2:** `uv run pytest tests/e2e/test_permission_matrix.py -k availability -q`. Expected: FAIL with 401/403.

**Step 3: Implement** `src/api/hidden.py`:

```python
"""Routes whose existence is not disclosed: every refused caller gets 404 (01.10#1)."""

from collections.abc import Callable, Coroutine
from http import HTTPStatus
from typing import Any

from fastapi import Request, Response
from fastapi.routing import APIRoute

from src.core.errors import DomainError, ErrorCode

_REFUSALS = (HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN)


class HiddenRoute(APIRoute):
    """Guards stay declared as dependencies; only their answer changes."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()

        async def _hidden(request: Request) -> Response:
            try:
                return await handler(request)
            except DomainError as exc:
                if exc.status in _REFUSALS:
                    raise DomainError(ErrorCode.NOT_FOUND, "Not found.") from exc
                raise

        return _hidden
```

In `admin/routes.py` register the route on `_hidden = APIRouter(route_class=HiddenRoute)`, with `responses=error_responses(ErrorCode.NOT_FOUND)`, and call `router.include_router(_hidden)` **after** the handler definition.

In `openapi.py` the schema must not advertise 401/403 for it:

```python
# Operations served by `HiddenRoute`.
_HIDDEN_OPERATIONS = frozenset({"admin_coach_availability"})
```

At the start of `_rewrite_errors`, after `codes` is final (just before `grouped`):

```python
    if operation.get("operationId") in _HIDDEN_OPERATIONS:
        codes = {
            code
            for code in codes
            if status_for(ErrorCode(code))
            not in (HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN)
        }
```

**Step 4:** `uv run pytest tests/e2e/test_permission_matrix.py tests/e2e/test_availability_routes.py tests/unit/test_route_guards.py tests/unit/test_openapi_schema.py tests/e2e/test_openapi_error_codes.py -q`. Expected: PASS.

**Step 5:** `git commit -m "fix(admin): hide coach availability from every other caller (TASK-001 US-01.10)"`

---

### Task 6: `PUT /me/avatar` + `POST /me/avatar/confirm` (01.11#3)

**Files:**
- Modify: `src/api/v1/me/routes.py:158-216`, `src/api/v1/me/schemas.py`, `src/api/openapi_examples.py`
- Test: `tests/e2e/test_avatar.py`, `tests/e2e/test_permission_matrix.py`

**Step 1: Failing tests.** In `test_avatar.py`: `_AVATAR = "/api/v1/me/avatar"`; replace `client.post(_UPLOAD_URL, ...)` with `client.put(_AVATAR, ...)`; read `upload["avatar_key"]`; confirm with `json={"avatar_key": ...}`; expected upload keys `{"upload_url", "avatar_key", "required_headers", "expires_at"}`. In the matrix:

```python
    Row(HTTPMethod.PUT, "/me/avatar", _BAD, _BAD, _BAD, _BAD, _BAD, {}),
    Row(HTTPMethod.POST, "/me/avatar/confirm", _BAD, _BAD, _BAD, _BAD, _BAD, {}),
```

**Step 2:** `uv run pytest tests/e2e/test_avatar.py -q`. Expected: FAIL with 404/405.

**Step 3: Implement.** Schemas:

```python
class AvatarUploadResponse(BaseModel):
    upload_url: str
    avatar_key: str
    required_headers: dict[str, str]
    expires_at: datetime


class ConfirmAvatarRequest(StrictRequest):
    avatar_key: str = Field(min_length=1, max_length=255)
```

Route: change the decorator to `@router.put("/avatar", response_model=AvatarUploadResponse, operation_id="me_avatar_upload", ...)` with the same `responses=`, rename the function `avatar_upload`, return `AvatarUploadResponse(upload_url=..., avatar_key=upload.object_key, ...)`. `avatar_confirm` takes `ConfirmAvatarRequest` and calls `service.confirm(principal.user_id, body.avatar_key)`. Add `EXAMPLES` entries for both new models. `ConfirmUploadRequest` / `UploadUrlResponse` stay for logos.

**Step 4:** `uv run pytest tests/e2e/test_avatar.py tests/e2e/test_permission_matrix.py tests/unit -q`. Expected: PASS.

**Step 5:** `git commit -m "feat(api)!: start the avatar upload with PUT /me/avatar (TASK-001 US-01.11)"`

---

### Task 7: S3 storage adapter (01.11#3, 01.14#2)

MinIO images are no longer pullable from Docker Hub (checked 2026-12-29), so tests use `localstack/localstack:4.9` with signature validation on. Do not bump the tag without checking whether the newer image requires an auth token. Use `context7` for boto3 and testcontainers APIs before writing.

**Files:**
- Create: `src/integrations/s3_storage.py`, `tests/integration/test_s3_storage.py`
- Modify: `src/core/config.py`, `src/api/lifespan.py`, `src/jobs/worker.py` (wherever `UnconfiguredObjectStorage()` is built: `grep -rn UnconfiguredObjectStorage src`), `tests/unit/test_config.py`, `pyproject.toml`

**Step 1:** `uv add boto3 && uv add --dev "boto3-stubs[s3]"`

**Step 2: Failing tests.**

```python
"""S3 adapter against a local S3-compatible server."""

from collections.abc import Iterator
from datetime import timedelta
from http import HTTPStatus
from uuid import uuid4

from boto3 import client as boto_client
from httpx import AsyncClient
from pytest import fixture, mark
from testcontainers.core.container import DockerContainer
from testcontainers.core.waiting_utils import wait_for_logs

from src.integrations.s3_storage import S3ObjectStorage, S3StorageConfig
from tests.fakes.clock import FrozenClock

pytestmark = mark.integration

_BUCKET = "identity-test"
_PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 100
_TTL = timedelta(minutes=5)


@fixture(scope="session")
def s3_endpoint() -> Iterator[str]:
    container = (
        DockerContainer("localstack/localstack:4.9")
        .with_env("SERVICES", "s3")
        .with_env("S3_SKIP_SIGNATURE_VALIDATION", "0")
        .with_exposed_ports(4566)
    )
    with container:
        wait_for_logs(container, "Ready.", timeout=60)
        endpoint = f"http://{container.get_container_host_ip()}:{container.get_exposed_port(4566)}"
        boto_client(
            "s3",
            endpoint_url=endpoint,
            region_name="us-east-1",
            aws_access_key_id="test",
            aws_secret_access_key="test",
        ).create_bucket(Bucket=_BUCKET)
        yield endpoint


@fixture
def storage(s3_endpoint: str, clock: FrozenClock) -> S3ObjectStorage:
    return S3ObjectStorage(
        S3StorageConfig(
            bucket=_BUCKET,
            region="us-east-1",
            endpoint_url=s3_endpoint,
            public_endpoint_url=None,
            public_base_url=f"{s3_endpoint}/{_BUCKET}",
            access_key_id="test",
            secret_access_key="test",
        ),
        clock,
    )


async def test__s3__presigned_upload_round_trip(storage: S3ObjectStorage) -> None:
    key = f"avatars/{uuid4()}/a.png"

    upload = await _presign(storage, key)
    async with AsyncClient() as http:
        response = await http.put(upload.url, content=_PNG, headers=dict(upload.headers))
    stored = await storage.describe(key)

    assert response.status_code == HTTPStatus.OK, response.text
    assert stored is not None
    assert (stored.size_bytes, stored.head) == (len(_PNG), _PNG[:16])
    assert await storage.read(key, max_bytes=8) == _PNG[:8]


async def test__s3__presigned_upload_cannot_overwrite(storage: S3ObjectStorage) -> None:
    key = f"avatars/{uuid4()}/a.png"
    upload = await _presign(storage, key)

    async with AsyncClient() as http:
        await http.put(upload.url, content=_PNG, headers=dict(upload.headers))
        again = await http.put(upload.url, content=_PNG, headers=dict(upload.headers))

    assert again.status_code == HTTPStatus.PRECONDITION_FAILED


async def test__s3__presigned_upload_rejects_another_size(storage: S3ObjectStorage) -> None:
    upload = await _presign(storage, f"avatars/{uuid4()}/a.png")
    headers = {k: v for k, v in upload.headers.items() if k != "Content-Length"}

    async with AsyncClient() as http:
        response = await http.put(upload.url, content=_PNG + b"x", headers=headers)

    assert response.status_code == HTTPStatus.FORBIDDEN


async def test__s3__missing_object_and_prefix_delete(storage: S3ObjectStorage) -> None:
    prefix = f"logos/{uuid4()}/"
    await storage.write(f"{prefix}a.png", _PNG, content_type="image/png")
    await storage.write(f"{prefix}b.png", _PNG, content_type="image/png")

    await storage.delete_prefix(prefix)

    assert await storage.describe(f"{prefix}a.png") is None
    assert await storage.read(f"{prefix}b.png", max_bytes=8) is None


async def _presign(storage: S3ObjectStorage, key: str):  # annotate with PresignedUpload
    return await storage.presign_upload(
        key=key, content_type="image/png", size_bytes=len(_PNG), expires_in=_TTL
    )
```

**Step 3:** `uv run pytest tests/integration/test_s3_storage.py -q`. Expected: ImportError.

**Step 4: Implement** `src/integrations/s3_storage.py`.

```python
"""S3-compatible `ObjectStorage`. boto3 is blocking, so every call runs in a worker thread."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from functools import partial

from anyio import to_thread
from boto3 import client as boto_client
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from src.core.ports import Clock, ObjectStorageError, PresignedUpload, StoredObject

_HEAD_BYTES = 16
_URL_TTL_SECONDS = 600
_MISSING = frozenset({"404", "NoSuchKey", "NotFound"})


@dataclass(frozen=True)
class S3StorageConfig:
    bucket: str
    region: str
    endpoint_url: str | None
    public_endpoint_url: str | None  # host clients can reach, when it differs
    public_base_url: str  # published logos
    access_key_id: str | None
    secret_access_key: str | None


class S3ObjectStorage:
    def __init__(self, config: S3StorageConfig, clock: Clock) -> None:
        self._bucket = config.bucket
        self._public_base_url = config.public_base_url.rstrip("/")
        self._clock = clock
        options = Config(
            signature_version="s3v4",
            s3={"addressing_style": "path"},
            connect_timeout=3,
            read_timeout=5,
            retries={"max_attempts": 2, "mode": "standard"},
            # Default checksums would be signed into presigned URLs that clients cannot satisfy.
            request_checksum_calculation="when_required",
            response_checksum_validation="when_required",
        )
        make = partial(
            boto_client,
            "s3",
            region_name=config.region,
            aws_access_key_id=config.access_key_id,
            aws_secret_access_key=config.secret_access_key,
            config=options,
        )
        self._client = make(endpoint_url=config.endpoint_url)
        self._signer = make(endpoint_url=config.public_endpoint_url or config.endpoint_url)

    async def presign_upload(
        self, *, key: str, content_type: str, size_bytes: int, expires_in: timedelta
    ) -> PresignedUpload:
        url = self._signer.generate_presigned_url(
            "put_object",
            Params={
                "Bucket": self._bucket,
                "Key": key,
                "ContentType": content_type,
                "ContentLength": size_bytes,
                "IfNoneMatch": "*",
            },
            ExpiresIn=int(expires_in.total_seconds()),
        )
        headers = {
            "Content-Type": content_type,
            "Content-Length": str(size_bytes),
            "If-None-Match": "*",
        }
        return PresignedUpload(url, headers, self._clock.now() + expires_in)

    async def describe(self, key: str) -> StoredObject | None:
        head = await _call(partial(self._client.head_object, Bucket=self._bucket, Key=key))
        if head is None:
            return None
        size = head["ContentLength"]
        first = await self.read(key, max_bytes=_HEAD_BYTES) if size else b""
        return None if first is None else StoredObject(size_bytes=size, head=first)

    async def scan(self, key: str) -> bool:
        """SEC-03 hook point: no scanner is chosen, so nothing is scanned."""
        return True

    async def read(self, key: str, *, max_bytes: int) -> bytes | None:
        def _download() -> bytes:
            body = self._client.get_object(Bucket=self._bucket, Key=key)["Body"]
            with body:
                return body.read(max_bytes)

        return await _call(_download)

    async def write(self, key: str, data: bytes, *, content_type: str) -> None:
        # CSP cannot be object metadata; `attachment` stops an SVG running when opened directly.
        await _call(
            partial(
                self._client.put_object,
                Bucket=self._bucket,
                Key=key,
                Body=data,
                ContentType=content_type,
                ContentDisposition="attachment" if content_type == "image/svg+xml" else "inline",
            )
        )

    async def delete(self, key: str) -> None:
        await _call(partial(self._client.delete_object, Bucket=self._bucket, Key=key))

    async def delete_prefix(self, prefix: str) -> None:
        def _purge() -> None:
            pages = self._client.get_paginator("list_object_versions").paginate(
                Bucket=self._bucket, Prefix=prefix
            )
            for page in pages:
                found = [*page.get("Versions", []), *page.get("DeleteMarkers", [])]
                if not found:
                    continue
                result = self._client.delete_objects(
                    Bucket=self._bucket,
                    Delete={
                        "Objects": [
                            {"Key": item["Key"], "VersionId": item["VersionId"]} for item in found
                        ]
                    },
                )
                # A 200 can still carry per-key failures; erasure must not treat that as done.
                if result.get("Errors"):
                    raise ObjectStorageError("some objects were not deleted")

        await _call(_purge)

    def url_for(self, key: str) -> str | None:
        if not key.startswith("avatars/"):
            return f"{self._public_base_url}/{key}"
        return self._signer.generate_presigned_url(
            "get_object",
            Params={"Bucket": self._bucket, "Key": key},
            ExpiresIn=_URL_TTL_SECONDS,
        )


async def _call[T](operation: Callable[[], T]) -> T | None:
    """None for a missing object; every other store failure is `ObjectStorageError`."""
    try:
        return await to_thread.run_sync(operation)
    except ClientError as exc:
        if exc.response["Error"]["Code"] in _MISSING:
            return None
        raise ObjectStorageError(exc.response["Error"]["Code"]) from exc
    except BotoCoreError as exc:
        raise ObjectStorageError(type(exc).__name__) from exc
```

Settings (all optional; unset bucket keeps the refusing stub):

```python
    s3_bucket: str | None = None
    s3_region: str = "us-east-1"
    s3_endpoint_url: str | None = None
    s3_public_endpoint_url: str | None = None
    s3_public_base_url: str | None = None
    s3_access_key_id: SecretStr | None = None
    s3_secret_access_key: SecretStr | None = None

    @model_validator(mode="after")
    def _check_s3(self) -> Self:
        if self.s3_bucket and not self.s3_public_base_url:
            raise ValueError("s3_public_base_url is required when s3_bucket is set")
        return self
```

Add a factory in `s3_storage.py` (above the private helpers; import `Settings`, `ObjectStorage` and `UnconfiguredObjectStorage`) and use it wherever the stub is built:

```python
def build_object_storage(settings: Settings, clock: Clock) -> ObjectStorage:
    if settings.s3_bucket is None or settings.s3_public_base_url is None:
        return UnconfiguredObjectStorage()
    key_id, secret = settings.s3_access_key_id, settings.s3_secret_access_key
    return S3ObjectStorage(
        S3StorageConfig(
            bucket=settings.s3_bucket,
            region=settings.s3_region,
            endpoint_url=settings.s3_endpoint_url,
            public_endpoint_url=settings.s3_public_endpoint_url,
            public_base_url=settings.s3_public_base_url,
            access_key_id=key_id.get_secret_value() if key_id else None,
            secret_access_key=secret.get_secret_value() if secret else None,
        ),
        clock,
    )
```

**Step 5: Prove both two-phase flows over HTTP.** Move the `s3_endpoint` and `storage` fixtures to `tests/conftest.py` if a second file needs them, then add to `test_s3_storage.py` two tests using `client` and `app_state` (`app_state.object_storage = storage` before the first request): (a) `PUT /api/v1/me/avatar`, upload with `httpx.AsyncClient`, `POST /confirm` returns 200 and fetching `avatar_url` returns the bytes; (b) `POST /api/v1/trainer/branding/logo/upload-url`, upload, `POST .../confirm` returns 200 with a `logo_url` under `logos/`. Reuse the valid PNG builder from `tests/e2e/test_branding_routes.py` (logo confirm parses the header, so the avatar `_PNG` bytes are rejected there).

**Step 6:** `uv run pytest tests/integration/test_s3_storage.py tests/unit/test_config.py -q`. Expected: PASS. If the overwrite or size test fails, the emulator does not enforce that rule: do **not** delete the test silently; report it and pick another server.

**Step 7:** `git commit -m "feat(storage): add an S3-compatible object storage adapter (TASK-001)"`

---

### Task 8: Commerce schema and erasure

**Files:**
- Create: `src/models/commerce.py`, `src/db/migrations/versions/0009_minimal_commerce.py`
- Modify: `src/db/migrations/env.py` and `tests/integration/test_migrations.py` (model imports, `_EXPECTED_TABLES`), `tests/conftest.py::_truncate` (`rsvps, payment_methods, events`), `src/repositories/erasure.py`, `src/services/erasure.py:~122`
- Test: `tests/integration/test_migrations.py`, existing erasure e2e

**Step 1: Failing test.** Add `"events", "rsvps", "payment_methods"` to `_EXPECTED_TABLES`, and in `tests/e2e/test_admin_erasure.py` insert a `PaymentMethod` for the erased user and assert the table has no row for it afterwards.

**Step 2:** Run both files. Expected: FAIL.

**Step 3: Implement.**

```python
class Event(TimestampMixin, Base):
    """Minimal Epic-02 slice: enough to request a paid RSVP."""

    __tablename__ = "events"
    __table_args__ = (
        CheckConstraint("starts_at < ends_at", name="span"),
        CheckConstraint(
            "(price_cents IS NULL) <> (token_price IS NULL) "
            "AND coalesce(price_cents, token_price) > 0",
            name="price",
        ),
        Index("ix_events_trainer_created", "trainer_id", "created_at"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid7)
    trainer_id: Mapped[UUID] = mapped_column(
        ForeignKey("trainer_profiles.user_id", ondelete="RESTRICT")
    )
    title: Mapped[str] = mapped_column(String(120))
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ends_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    timezone: Mapped[str] = mapped_column(String(64))
    price_cents: Mapped[int | None] = mapped_column(Integer)
    token_price: Mapped[int | None] = mapped_column(Integer)


class Rsvp(TimestampMixin, Base):
    """Ledger of the local purchase adapter.

    NO foreign keys on purpose: the adapter writes in its own transaction while the caller holds
    FOR UPDATE on the parent user. An FK check needs KEY SHARE on that row and would wait until
    the gateway timeout.
    """

    __tablename__ = "rsvps"
    __table_args__ = (
        UniqueConstraint("approval_id", name="uq_rsvps_approval_id"),
        Index(
            "uq_rsvps_confirmed_player_event",
            "player_profile_id",
            "event_id",
            unique=True,
            postgresql_where=text("status = 'confirmed'"),
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid7)
    approval_id: Mapped[UUID]  # idempotency key of the gateway call
    player_profile_id: Mapped[UUID | None]  # NULL only on a cancellation tombstone
    trainer_id: Mapped[UUID | None]
    event_id: Mapped[UUID | None]
    amount_cents: Mapped[int | None] = mapped_column(Integer)
    token_amount: Mapped[int | None] = mapped_column(Integer)
    status: Mapped[RsvpStatus] = mapped_column(enum_column(RsvpStatus, "status"))


class PaymentMethod(TimestampMixin, Base):
    """Holds only the provider's opaque token, never card data (PCI DSS)."""

    __tablename__ = "payment_methods"
    __table_args__ = (
        Index(
            "uq_payment_methods_active_token",
            "user_id",
            "provider_token",
            unique=True,
            postgresql_where=text("is_active"),
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid7)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    provider_token: Mapped[str] = mapped_column(String(80))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
```

Add `class RsvpStatus(StrEnum): CONFIRMED = "confirmed"; CANCELLED = "cancelled"` to `models/enums.py`.

Migration `0009` (`down_revision = "0008"`): three `op.create_table` calls mirroring the models exactly, with the same constraint and index names (`ck_events_span`, `ck_events_price`, `ck_rsvps_status`, `fk_events_trainer_id_trainer_profiles`, `fk_payment_methods_user_id_users`, `pk_*`), `created_at`/`updated_at` via the `_timestamps()` helper of `0004`, and the `APP_DB_ROLE` grant by copying `_grant_app_role()` from `0004_admin_phase.py` (keeping its `audit_log` REVOKE). `downgrade` drops `payment_methods`, `rsvps`, `events`. `test__migration__matches_orm_metadata` checks the match.

Erasure: add to `ErasureRepository` and call right after `delete_availability`:

```python
    async def delete_payment_methods(self, user_ids: Sequence[UUID]) -> None:
        await self._session.execute(delete(PaymentMethod).where(PaymentMethod.user_id.in_(user_ids)))
```

`rsvps` holds ids only and stays (01.13#3).

**Step 4:** `uv run pytest tests/integration/test_migrations.py tests/e2e/test_admin_erasure.py -q`. Expected: PASS.

**Step 5:** `git commit -m "feat(db): add events, rsvps and payment methods (TASK-001)"`

---

### Task 9: Events endpoints (01.06#3 "read own events")

**Files:**
- Create: `src/repositories/events.py`, `src/services/events.py`, `src/api/v1/events/{__init__,routes,schemas}.py`
- Modify: `src/api/v1/trainer/routes.py`, `src/api/v1/router.py`, `src/services/factory.py`, `src/api/providers.py`, `tests/helpers.py`, matrix, `EXAMPLES`
- Test: `tests/e2e/test_events_routes.py`

**Step 1: Failing test.** Add `create_event(session, trainer, *, starts_at, price_cents=2500, token_price=None) -> Event` to `tests/helpers.py`. Tests: (1) trainer `POST /api/v1/trainer/events` returns 201; (2) a child of a linked dependent sees it in `GET /api/v1/events`; (3) an event of another trainer is absent; (4) an ended event is absent; (5) `ends_at <= starts_at` or both prices set returns 422. Matrix rows:

```python
    Row(HTTPMethod.POST, "/trainer/events", _BAD, _NO, _NO, _NO, _NO, {}),
    Row(HTTPMethod.GET, "/events", _NO, _NO, _OK, _OK, _NO),
```

**Step 2:** `uv run pytest tests/e2e/test_events_routes.py -q`. Expected: 404.

**Step 3: Implement.**

```python
class CreateEvent(StrictRequest):
    title: str = Field(min_length=1, max_length=120)
    starts_at: AwareDatetime
    ends_at: AwareDatetime
    timezone: Timezone
    price_cents: int | None = Field(default=None, gt=0, le=10_000_000)
    token_price: int | None = Field(default=None, gt=0, le=1_000_000)

    @field_validator("timezone")
    @classmethod
    def _known_timezone(cls, zone: str) -> str:
        return known_timezone(zone)

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if self.ends_at <= self.starts_at:
            raise ValueError("ends_at must be after starts_at")
        if (self.price_cents is None) == (self.token_price is None):
            raise ValueError("exactly one of price_cents and token_price is required")
        return self
```

`EventResponse` (`ConfigDict(from_attributes=True)`): `id, trainer_id, title, starts_at, ends_at, timezone, price_cents, token_price`.

Repository: `add(event)`, `get(trainer_id, event_id)` (tenant id required, no bare get), `list_upcoming(trainer_id, page, *, now)` using `keyset_after(Event.created_at, Event.id, page.after)`, `ends_at > now`, `limit(page.fetch_size)`. Service: `create(trainer_id, NewEvent)` takes `lock_active_trainer_for_share` (404 if false) then adds; `list_upcoming` wraps the repository with `build_page`. Routes: `POST /trainer/events` uses the same role + `require_tenant_scope` pair as the other trainer routes; `GET /events` uses `require_role(Role.PLAYER)` + `require_tenant_scope` and returns `CursorPage[EventResponse]`.

**Step 4:** `uv run pytest tests/e2e/test_events_routes.py tests/e2e/test_permission_matrix.py tests/unit -q`. Expected: PASS.

**Step 5:** `git commit -m "feat(events): add minimal event create and list endpoints (TASK-001 US-01.06)"`

---

### Task 10: Local purchase and RSVP adapters (01.05#4)

**Files:**
- Create: `src/integrations/local_commerce.py`, `tests/integration/test_local_commerce.py`
- Modify: `src/core/ports.py` (`PurchaseGateway.complete`), `src/services/approvals.py:~320`, `src/integrations/stub_gateways.py`, `tests/fakes/purchases.py`, `tests/unit/test_stub_gateways.py`, `src/api/lifespan.py`

**Step 1:** Add `player_profile_id: UUID` and `trainer_id: UUID` to `PurchaseGateway.complete`, the stub, the fake and the stub test; pass `approval.player_profile_id` and `approval.trainer_id` from `_complete_purchase`. Run `uv run pytest tests/integration/test_approval_service.py -q`: PASS.

**Step 2: Failing tests** on committed data (`migrated_engine`, `clean_committed_data`, `create_session_factory(migrated_engine)`):
- `complete` twice with one `approval_id` creates one row;
- `cancel` before `complete` returns `NOT_CHARGED`, and the later `complete` raises `PurchaseNotChargedError`;
- `cancel` after `complete` returns `CHARGED`;
- `subject_type="content"` and an unknown event raise `PurchaseNotChargedError`;
- a second `approval_id` for the same player and event raises `PurchaseNotChargedError`;
- `LocalRsvpGateway` returns the id of a future confirmed row, and `[]` once the clock passes `starts_at`.

**Step 3: Implement.** First add `EVENT_RSVP = "event_rsvp"  # purchase subject type` to `src/core/ports.py`.

```python
"""Stand-in for Epic-02/05 while they do not exist. Records bookings; moves NO money."""

from collections.abc import Sequence
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.errors import ErrorCode
from src.core.ports import EVENT_RSVP, ChargeState, Clock, PurchaseNotChargedError
from src.db.session import SessionFactory
from src.models.commerce import Event, Rsvp
from src.models.enums import RsvpStatus


class LocalPurchaseGateway:
    """Own session per call (port rule). Idempotent by `approval_id` through its unique index."""

    def __init__(self, sessions: SessionFactory, clock: Clock) -> None:
        self._sessions = sessions
        self._clock = clock

    async def complete(
        self,
        *,
        approval_id: UUID,
        player_profile_id: UUID,
        trainer_id: UUID,
        subject_type: str,
        subject_id: UUID,
        amount_cents: int | None,
        token_amount: int | None,
    ) -> None:
        if subject_type != EVENT_RSVP:
            raise _not_charged(ErrorCode.NOT_AVAILABLE, "This purchase type is not available yet.")
        async with self._sessions() as session, session.begin():
            row = await _by_approval(session, approval_id)
            if row is None:
                event = await session.get(Event, subject_id)
                if event is None or event.trainer_id != trainer_id:
                    raise _not_charged(ErrorCode.NOT_FOUND, "Not found.")
                if event.starts_at <= self._clock.now():
                    raise _not_charged(
                        ErrorCode.INVALID_STATE_TRANSITION, "The event has started."
                    )
                await session.execute(
                    insert(Rsvp)
                    .values(
                        approval_id=approval_id,
                        player_profile_id=player_profile_id,
                        trainer_id=trainer_id,
                        event_id=subject_id,
                        amount_cents=amount_cents,
                        token_amount=token_amount,
                        status=RsvpStatus.CONFIRMED,
                    )
                    .on_conflict_do_nothing()
                )
                row = await _by_approval(session, approval_id)
            if row is None:  # the other unique index: this player already has the event
                raise _not_charged(ErrorCode.INVALID_STATE_TRANSITION, "Already booked.")
            if row.status is RsvpStatus.CANCELLED:
                raise _not_charged(ErrorCode.NOT_AVAILABLE, "The purchase was cancelled.")

    async def cancel(self, *, approval_id: UUID) -> ChargeState:
        """A tombstone takes the unique key, so a late `complete` cannot book."""
        async with self._sessions() as session, session.begin():
            await session.execute(
                insert(Rsvp)
                .values(approval_id=approval_id, status=RsvpStatus.CANCELLED)
                .on_conflict_do_nothing(index_elements=[Rsvp.approval_id])
            )
            row = await _by_approval(session, approval_id)
        charged = row is not None and row.status is RsvpStatus.CONFIRMED
        return ChargeState.CHARGED if charged else ChargeState.NOT_CHARGED


class LocalRsvpGateway:
    def __init__(self, sessions: SessionFactory, clock: Clock) -> None:
        self._sessions = sessions
        self._clock = clock

    async def future_paid_commitment_ids(
        self, *, player_profile_id: UUID, trainer_ids: Sequence[UUID]
    ) -> Sequence[UUID]:
        statement = (
            select(Rsvp.id)
            .join(Event, Event.id == Rsvp.event_id)
            .where(
                Rsvp.player_profile_id == player_profile_id,
                Rsvp.trainer_id.in_(trainer_ids),
                Rsvp.status == RsvpStatus.CONFIRMED,
                Event.starts_at > self._clock.now(),
            )
            .order_by(Rsvp.id)
        )
        async with self._sessions() as session:
            return list((await session.execute(statement)).scalars())


async def _by_approval(session: AsyncSession, approval_id: UUID) -> Rsvp | None:
    result = await session.execute(select(Rsvp).where(Rsvp.approval_id == approval_id))
    return result.scalar_one_or_none()


def _not_charged(code: ErrorCode, message: str) -> PurchaseNotChargedError:
    return PurchaseNotChargedError(code, message)
```

Wiring in `lifespan.py` (A7):

```python
    session_factory = create_session_factory(engine)
    local_commerce = settings.environment != "production"
    ...
        rsvp=(
            LocalRsvpGateway(session_factory, clock) if local_commerce else NoCommitmentsRsvpGateway()
        ),
        purchases=(
            LocalPurchaseGateway(session_factory, clock)
            if local_commerce
            else UnavailablePurchaseGateway()
        ),
```

An approve now holds two pooled connections (request and adapter). The default pool is 5 + 10 overflow, so more than about 7 concurrent approves in one process wait; acceptable for a stand-in, recorded in the docs.

**Step 4:** `uv run pytest tests/integration/test_local_commerce.py tests/integration/test_approval_service.py tests/integration/test_approval_races.py tests/unit -q`. Expected: PASS.

**Step 5:** `git commit -m "feat(approvals): add a local purchase and RSVP adapter (TASK-001 US-01.05)"`

---

### Task 11: RSVP purchase endpoint (01.05#1, 01.06#3)

**Files:**
- Create: `src/services/rsvps.py`
- Modify: `src/api/v1/events/{routes,schemas}.py`, `src/services/factory.py`, `src/api/providers.py`, matrix, `EXAMPLES`
- Test: `tests/e2e/test_events_routes.py`

**Step 1: Failing tests.**
- child RSVP returns 202 `{approval_id, status: "pending", expires_at}`; `purchases.calls == []`; a `notify_parent_approval_request` job is queued;
- repeating it returns the same `approval_id`;
- adult with a verified email returns 201 and one gateway call; unverified returns 403 `EMAIL_NOT_VERIFIED`;
- child, token event, `token_spend_requires_approval=False` returns 201;
- another trainer's event returns 404; a started event returns 409.

Matrix row: `Row(HTTPMethod.POST, f"/events/{_MISSING}/rsvp", _NO, _NO, _GONE, _GONE, _NO),`

**Step 2:** Run. Expected: FAIL with 404/405.

**Step 3: Implement.** `PlayerRepository` already has `child_profile` and `own_profile`. Add to `EventRepository`:

```python
    async def is_booked(self, player_profile_id: UUID, event_id: UUID) -> bool:
        result = await self._session.execute(
            select(
                exists().where(
                    Rsvp.player_profile_id == player_profile_id,
                    Rsvp.event_id == event_id,
                    Rsvp.status == RsvpStatus.CONFIRMED,
                )
            )
        )
        return bool(result.scalar_one())
```

Service:

```python
_DIRECT_BOOKINGS = UUID("6f1c1b0e-9f55-4d4e-9d0a-2d6c7b1f4a11")  # uuid5 namespace
_GATEWAY_TIMEOUT_SECONDS = 5.0


@dataclass(frozen=True)
class RsvpOutcome:
    event_id: UUID
    player_profile_id: UUID
    approval: ApprovalView | None  # None: booked now


class RsvpService:
    def __init__(
        self,
        *,
        uow: UnitOfWork,
        events: EventRepository,
        players: PlayerRepository,
        users: UserRepository,
        approvals: ApprovalService,
        purchases: PurchaseGateway,
        clock: Clock,
    ) -> None: ...  # assign each to self._<name>

    async def request(self, user_id: UUID, trainer_id: UUID, event_id: UUID) -> RsvpOutcome:
        async with self._uow.begin():
            event = await self._events.get(trainer_id, event_id)
            if event is None:
                raise _not_found()
            if event.starts_at <= self._clock.now():
                raise DomainError(ErrorCode.INVALID_STATE_TRANSITION, "The event has started.")
            child = await self._players.child_profile(user_id)
            player = child or await self._players.own_profile(user_id)
            if player is None:
                raise _not_found()
            if await self._events.is_booked(player.id, event.id):
                raise DomainError(ErrorCode.INVALID_STATE_TRANSITION, "Already booked.")
            if child is None:
                user = await self._users.get_by_id(user_id)
                if user is None or not user.is_email_verified:  # BR-012
                    raise DomainError(ErrorCode.EMAIL_NOT_VERIFIED, "Verify your email first.")
        if child is not None:
            # Outside our transaction: `ApprovalService` opens its own on the same session.
            approval = await self._approvals.request(
                user_id,
                NewPurchase(
                    trainer_id=trainer_id,
                    subject_type=EVENT_RSVP,
                    subject_id=event.id,
                    amount_cents=event.price_cents,
                    token_amount=event.token_price,
                ),
            )
            if approval is not None:
                return RsvpOutcome(event.id, player.id, approval)
        await self._book(player.id, trainer_id, event)
        return RsvpOutcome(event.id, player.id, None)

    async def _book(self, player_id: UUID, trainer_id: UUID, event: Event) -> None:
        """Direct purchase. The key is derived, so a retry cannot book twice."""
        try:
            async with timeout(_GATEWAY_TIMEOUT_SECONDS):
                await self._purchases.complete(
                    approval_id=uuid5(_DIRECT_BOOKINGS, f"{player_id}:{event.id}"),
                    player_profile_id=player_id,
                    trainer_id=trainer_id,
                    subject_type=EVENT_RSVP,
                    subject_id=event.id,
                    amount_cents=event.price_cents,
                    token_amount=event.token_price,
                )
        except TimeoutError as exc:
            raise DomainError(ErrorCode.NOT_AVAILABLE, "Booking service did not respond.") from exc
```

`EVENT_RSVP` comes from `src/core/ports.py` (Task 10).

Route: `POST /events/{event_id}/rsvp`, player role + tenant scope, `response_model=RsvpPending | RsvpConfirmed`, `status_code=201`; set `response.status_code = HTTPStatus.ACCEPTED` when `outcome.approval` is present. `RsvpPending(approval_id: UUID, status: Literal["pending"], expires_at: datetime)`; `RsvpConfirmed(event_id: UUID, player_profile_id: UUID, status: Literal["confirmed"])`. Declare the 202 model in `responses=` with `error_responses(FORBIDDEN, NOT_FOUND, INVALID_STATE_TRANSITION, EMAIL_NOT_VERIFIED, NOT_AVAILABLE)`.

**Step 4:** `uv run pytest tests/e2e/test_events_routes.py tests/e2e/test_permission_matrix.py tests/unit -q`. Expected: PASS.

**Step 5:** `git commit -m "feat(events): request a paid RSVP, 202 for children (TASK-001 US-01.05)"`

---

### Task 12: Approve succeeds end to end (01.05#4)

**Files:**
- Create: `tests/integration/test_rsvp_approval_flow.py`

**Step 1: Test** with committed data and the real adapters. Build `ServiceDeps` with `replace(service_deps, purchases=LocalPurchaseGateway(factory, clock), rsvp=LocalRsvpGateway(factory, clock))`, one `AsyncSession(migrated_engine)` per actor step, as in `test_approval_races.py`. Assert:

1. child RSVP gives a pending approval;
2. parent `approve` returns `approved` (this also proves no lock wait between the two sessions);
3. exactly one `rsvps` row with `status=confirmed` and `approval_id` equal to the approval;
4. `players().delete(...)` for that dependent raises `ACTIVE_COMMITMENTS` with that rsvp id in `details["rsvp_ids"]`;
5. ten parallel approves with different keys on a fresh approval give one success and one row.

**Step 2:** `uv run pytest tests/integration/test_rsvp_approval_flow.py -q`. Expected: PASS. A failure after about 5 s with `NOT_AVAILABLE` means a lock wait: check that `rsvps` has no foreign keys.

**Step 3:** `git commit -m "test(approvals): cover approve with the local adapter (TASK-001 US-01.05)"`

---

### Task 13: Payment-method endpoints (01.06#4)

**Files:**
- Create: `src/repositories/payment_methods.py`, `src/services/payment_methods.py`, `src/api/v1/me/payment_methods.py`, `src/api/v1/me/payment_method_schemas.py`
- Modify: `src/api/v1/router.py`, factory, providers, matrix, `EXAMPLES`
- Test: `tests/e2e/test_payment_methods.py`

**Step 1: Failing tests.** Adult add (201), list, delete (204); duplicate token returns the existing row (200); another user's id returns 404; a PAN-like body `{"provider_token": "4111111111111111"}` returns 422 and the value is not echoed; child gets 403 `CHILD_FORBIDDEN` on all three. Matrix rows:

```python
    Row(HTTPMethod.GET, "/me/payment-methods", _NO, _NO, _OK, _NO, _NO),
    Row(HTTPMethod.POST, "/me/payment-methods", _NO, _NO, _BAD, _NO, _NO, {}),
    Row(HTTPMethod.DELETE, f"/me/payment-methods/{_MISSING}", _NO, _NO, _GONE, _NO, _NO),
```

**Step 2:** Run. Expected: 404.

**Step 3: Implement.**

```python
class AddPaymentMethod(StrictRequest):
    # The pattern cannot match a card number: raw PAN must never reach this service.
    provider_token: str = Field(pattern=r"^pm_[A-Za-z0-9]{8,64}$")


class PaymentMethodResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    created_at: datetime
```

Repository: `find_active(user_id, token)`, `get_active(user_id, method_id)`, `list_active(user_id, page)`, `add`. Service: `add` locks the user row (`get_for_update`, ACTIVE, else 404; serialises with erasure and with a parallel duplicate) and returns `(row, is_new)`; `remove` sets `is_active = False`, 404 when not found. Each query filters by `user_id`. Routes: prefix `/me/payment-methods`, every handler depends on `require_parent` (that dependency is what `GUARD_CODES` uses to document `CHILD_FORBIDDEN`).

**Step 4:** `uv run pytest tests/e2e/test_payment_methods.py tests/e2e/test_permission_matrix.py tests/unit -q`. Expected: PASS.

**Step 5:** `git commit -m "feat(api): add payment method endpoints closed to child logins (TASK-001 US-01.06)"`

---

### Task 14: Docs and final verification

**Files:** `specs/api-designer-spec.md`, `specs/architect-architecture.md`, `specs/MANIFEST.md`, `README.md`

**Step 1:** Read `specs/MANIFEST.md` first. In `api-designer-spec.md` edit in place (no duplicated sections): error table (`ACTIVE_COMMITMENTS` details, hidden admin route), `PUT /me/avatar`, register rule (A1), link source values, events / RSVP / payment-method endpoints, endpoint index. In `architect-architecture.md`: adapters, the no-FK rule on `rsvps`, P2-D11 change, two connections per approve.

**Step 2:** `README.md`: replace the "no adapter exists yet" paragraphs with the `S3_*` variable names (names only) and the bucket requirements: CORS for `PUT`/`GET` with `Content-Type`, `If-None-Match`; public read on `logos/*` only; lifecycle expiry on `uploads/`; `Content-Security-Policy: default-src 'none'` on SVG responses at the CDN or proxy (S3 cannot set it). State that the local purchase adapter moves no money and is off in production.

**Step 3:** Full gate:

```bash
uv run pytest -q
uv run pytest --cov=src --cov-report=term-missing -q   # >= 85 % on src/services and src/api
uv run ruff check . && uv run ruff format --check . && uv run mypy .
uv run alembic check   # needs a database; skip if test__migration__matches_orm_metadata passed
```

**Step 4:** Walk the 12 criteria in the spec and name one passing test for each. Then `/code-reviewer`.

**Step 5:** `git commit -m "docs(spec): record the Epic-01 partial-criteria changes (TASK-001)"`
