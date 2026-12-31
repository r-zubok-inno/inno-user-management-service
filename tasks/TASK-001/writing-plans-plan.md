# Epic-01 P0 Scaffolding + P1 Auth Core Implementation Plan

**Task:** TASK-001

> **For Claude:** Use `git-worktrees` to create isolated workspace, then implement with `coder` skill.
> The worktree already exists: `.worktrees/epic-01-user-management`, branch `feature/epic-01-user-management`. Work there.

**Goal:** Build the runnable foundation (P0) and the authentication core (P1) of the identity service: login, refresh rotation with 5 s grace, logout, password reset, email verification, trainer setup, forced password change, `GET/PATCH /me`, `POST /me/password`, and `deps.py` (principal, role, tenant scope), plus the spec cleanup that closes the open items.

**Architecture:** Layer-first `src/` (`api -> services -> repositories -> models`), services own transactions through a `UnitOfWork` that flushes buffered jobs after commit. Tenant is a JWT claim; user state is read per request through a 30 s Redis hash cache. Refresh rotation keeps the encrypted grace successor in Postgres. All time comes from an injected `Clock`. Contract source: `specs/api-designer-spec.md`; decisions: `specs/architect-architecture.md`, `tasks/TASK-001/brainstorm-design.md`.

**Tech Stack:** Python >= 3.14, uv, FastAPI, SQLAlchemy 2 async + asyncpg, Alembic, PostgreSQL 16, Redis 7, argon2-cffi, PyJWT, zxcvbn, cryptography, structlog, ARQ; pytest, pytest-asyncio, testcontainers, fakeredis, httpx, ruff, mypy (strict).

---

## Scope

| In scope (this plan) | Out of scope (later plans) |
|:---|:---|
| P0: deps, config, errors, logging, ports, DB/UoW, models + migration, test infrastructure | P2 profile graph (`trainer_profiles`, links, share links, registration, `switch-context`, avatar, email-change) |
| P1: FR-001..007, FR-010..013 (principal/role/tenant), FR-060, forced password change, `POST /me/password` | P3 admin (provisioning, impersonation, erasure) |
| Spec cleanup (Task 21): open items, upstream docs, G-16 result | P4 approvals, child login, branding |
| Jobs needed by P1: `send_password_reset`, `send_verification_email` | `send_trainer_invite`, `send_welcome_email`, other jobs |

## Decisions and assumptions to confirm before coding

Each item is something the earlier documents leave open or contradict. The plan uses the **default** shown. If you disagree, change the plan before Task 1.

| # | Topic | Default used in this plan | Why it matters |
|:---|:---|:---|:---|
| A1 | Access JWT needs the refresh **family id** | Add claim `fid` (beside `sub, role, trainer_id, act?, jti`) | `POST /me/password` must "revoke every other family, keep the caller's". Without `fid` the server cannot tell which family the caller uses. Spec BR-003 claim list gains one claim. |
| A2 | Email jobs need the raw one-time token | The raw token is a job argument (`ott_id`, `token`); the job loads the recipient from the DB by `ott_id`. ARQ `keep_result=0`; `token` is redacted in logs | BR-015 says jobs take ids, SEC-05 says tokens are stored hashed. The token must reach the mail somehow. Alternative: an encrypted `delivery_ciphertext` column on `one_time_tokens` (more schema, no secret in Redis). Redis already holds refresh-grace-free state only, so this is a real trade-off. |
| A3 | Rate limit for unauthenticated routes | 300/min **per IP** on `refresh`, `verify-email`, `password-reset/confirm`, `setup` | Spec only defines "300/min per principal" and lists `429` on these routes. |
| A4 | Principal cache layout | One Redis hash per user: `principal:{user_id}`, field = `trainer_id` or `-`, TTL 30 s | Architect doc uses key `principal:{user_id}:{trainer_id}`. A hash lets `DEL principal:{user_id}` invalidate every tenant context without `SCAN`. Same TTL and semantics. |
| A5 | Tenant checks before P2 | `TenantContextService` is a seam. P1 rules: trainer valid iff `trainer_id == user.id`; super_admin valid iff `trainer_id is None`; player/coach get `trainer_id = None` | The link tables arrive in P2. P2 replaces only this service. |
| A6 | Tokens with `act` (impersonation) | Rejected with `401 UNAUTHENTICATED` in P1 | Fail closed until P3 implements the session check. |
| A7 | `POST /me/players/{id}/login` phase | Stays P4 (spec Open Items) | Not touched by this plan. |
| A8 | Email delivery | `ConsoleEmailSender` (logs the link only when `ENVIRONMENT=local`). No SMTP adapter | Q-01.04 (which mails at launch) and the provider are undecided. The `EmailSender` Protocol keeps the swap local. |
| A9 | Worker entry point | `src/jobs/identity_jobs.py` (functions) and `src/jobs/worker.py` (`WorkerSettings`) | Architect doc puts both in one file. A `WorkerSettings` class reads env at import time, which breaks unit tests that import the functions. |
| A10 | Password-reset timing | Unknown email still does the same rate-limit and one DB read; the two INSERTs are skipped | Spec says "similar latency". Residual difference is about 2 INSERTs. Accepted; documented in the service. |

## Pre-checks already done (2026-12-14)

- **G-16 (cp314 wheels): resolved for P0-P1.** `uv pip compile --python-version 3.14 --only-binary :all:` resolved: fastapi 0.168.0, sqlalchemy 2.1.10, asyncpg 0.32.0, argon2-cffi 25.1.0, pyjwt 2.15.1, zxcvbn 4.5.0, cryptography 51.0.1, arq 0.28.0, redis 5.3.1 (pinned by arq), alembic 1.20.1, structlog 26.1.0, pydantic 2.14.4, and dev: pytest 9.2.0, pytest-asyncio 1.5.0, testcontainers 4.15.0, fakeredis 2.41.0, ruff 0.17.7, mypy 2.4.1. Recorded in Task 21.
- `uuid.uuid7()` exists in the stdlib (Python 3.14).
- Probe results used below: zxcvbn scores `password1234` = 1 and `aaaaaaaaaaaa` = 0 (weak), `correct-horse-battery-staple-91` = 4 (strong); PyJWT rejects `alg=none` with `InvalidAlgorithmError` when `algorithms=["HS256"]`; `EXPIRE ... NX` and hashes work in fakeredis.
- Docker is available, so testcontainers Postgres can run.

## Context for the engineer

- Repo state: `pyproject.toml` has `dependencies = []`, build backend `uv_build` with `module-name = "src"`. `src/__init__.py` exists and nothing else. No `tests/`.
- `AGENTS.md` rules that bite here: run tests and lint before claiming completion; never read or commit `.env` or `secrets/`; no `rm -rf`, `sudo`, `chmod 777`; no `--no-verify`; no unprefixed `.md` files in `tasks/` or `specs/`.
- Code style (user standard): explicit type hints (`str | None`), module-level explicit imports (`from http import HTTPStatus`, never `import requests`), public functions at the top of a module and `_private` helpers at the bottom, no names like `_data`/`_obj`/`_temp`, no bare `except`, `raise ... from exc`.
- Test style: `test__<component>__<behavior>()`; file order imports -> constants -> fixtures -> tests -> helpers; patch where used; mock only external systems (Redis is `fakeredis`, Postgres is a real container, queue/email are in-memory fakes); assert on whole structures (`assert response.json() == expected`), not substrings.
- Commits: conventional commits. End every commit message with the trailer `Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>` (second `-m`). Before each commit run the **gate**:
  `uv run ruff check . && uv run ruff format --check . && uv run mypy src tests && uv run pytest -m "not integration"`
  and, from Task 6 on, also `uv run pytest` (needs Docker). Run `/verify` at the end of P0 (after Task 7), at the end of P1 (Task 22).
- Secrets: tests use obviously fake values (`"x" * 32`-style constants in `tests/conftest.py`). Never paste real keys. Settings come from env vars; names: `DATABASE_URL`, `REDIS_URL`, `JWT_SIGNING_KEY`, `JWT_KID`, `HASH_SALT`, `ENVIRONMENT`, `FRONTEND_BASE_URL`, `APP_DB_ROLE` (optional, migrations only).
- Test pyramid in this plan: unit (`tests/unit`, no Docker), integration (`tests/integration`, Postgres container, marked `integration`), e2e (`tests/e2e`, `httpx.AsyncClient` against the real app factory with dependency overrides, marked `integration` because it uses the DB). There are **no tests that parse Markdown**; documentation changes are checked with the grep commands in Task 21.
- Where to look up library APIs if a signature here does not match your installed version: use the `context7` skill (`sqlalchemy` `join_transaction_mode`, `testcontainers` `PostgresContainer`, `arq` `Retry`).

## File map

```
alembic.ini
src/
  main.py                          # create_app() factory (run with uvicorn --factory)
  api/{state,deps,errors,middleware,lifespan}.py
  api/v1/router.py
  api/v1/common/{schemas,responses}.py
  api/v1/auth/{schemas,routes}.py
  api/v1/me/{schemas,routes}.py
  core/{config,clock,errors,logging,ports,context,rate_limit,security}.py
  db/{base,session}.py
  db/migrations/{env.py,script.py.mako,versions/0001_identity_core.py}
  models/{enums,identity,audit}.py
  repositories/{users,refresh_tokens,one_time_tokens,audit}.py
  services/{audit,tenancy,sessions,principal_cache,auth,profile,factory}.py
  integrations/{arq_queue,console_email}.py
  jobs/{identity_jobs,worker}.py
tests/
  conftest.py  helpers.py
  fakes/{clock,queue,email}.py
  unit/...  integration/...  e2e/...
```

Every package directory gets an empty `__init__.py` (the build backend packages `src` as a module).

---

# Phase 0: Scaffolding

### Task 1: Dependencies and tool configuration

**Files:**
- Modify: `pyproject.toml`, `uv.lock`
- Create: `tests/__init__.py`, `tests/unit/__init__.py`, `tests/integration/__init__.py`, `tests/e2e/__init__.py`, `tests/fakes/__init__.py`, and `__init__.py` for every `src/` package listed in the file map

**Step 1: Add dependencies**

```bash
uv add fastapi "uvicorn[standard]" "sqlalchemy[asyncio]" asyncpg alembic pydantic-settings "pydantic[email]" argon2-cffi pyjwt zxcvbn cryptography redis structlog arq anyio tzdata
uv add --dev pytest pytest-asyncio pytest-mock pytest-cov httpx ruff mypy "testcontainers[postgres]" fakeredis
```

Expected: `pyproject.toml` has `[project] dependencies` and `[dependency-groups] dev`; `uv.lock` updated; no resolution error on Python 3.14.

**Step 2: Append tool configuration to `pyproject.toml`**

```toml
[tool.pytest.ini_options]
testpaths = ["tests"]
asyncio_mode = "auto"
asyncio_default_fixture_loop_scope = "session"
asyncio_default_test_loop_scope = "session"
addopts = "-ra --strict-markers"
markers = ["integration: needs Docker (Postgres via testcontainers)"]

[tool.ruff]
line-length = 100
target-version = "py314"

[tool.ruff.lint]
select = ["E", "F", "I", "UP", "B", "SIM", "ASYNC", "S", "N"]

[tool.ruff.lint.per-file-ignores]
"tests/**" = ["S101", "S105", "S106"]

[tool.mypy]
python_version = "3.14"
strict = true
plugins = ["pydantic.mypy"]

[[tool.mypy.overrides]]
module = ["zxcvbn"]
ignore_missing_imports = true

[tool.coverage.run]
source = ["src"]
omit = ["src/api/lifespan.py", "src/jobs/worker.py"]
```

**Step 3: Create the empty package files**

```bash
mkdir -p src/{api/v1/common,api/v1/auth,api/v1/me,core,db/migrations/versions,models,repositories,services,integrations,jobs} \
         tests/{unit,integration,e2e,fakes}
find src tests -type d -not -path "*/versions" -not -name __pycache__ -exec sh -c 'test -f "$1/__init__.py" || touch "$1/__init__.py"' _ {} \;
```

(`db/migrations` and `db/migrations/versions` are not Python packages; delete the two `__init__.py` files the command created there: `rm src/db/migrations/__init__.py src/db/migrations/versions/__init__.py`.)

**Step 4: Verify**

Run: `uv run python -c "import fastapi, sqlalchemy, asyncpg, argon2, jwt, zxcvbn, cryptography, redis, structlog, arq, anyio, tzdata; print('ok')"`
Expected: `ok`

Run: `uv run pytest`
Expected: `no tests ran` (exit code 5 is fine at this point).

Run: `uv run ruff check . && uv run mypy src`
Expected: no findings.

**Step 5: Commit**

```bash
git add pyproject.toml uv.lock src tests
git commit -m "chore: add runtime and dev dependencies, tool config, package skeleton" -m "Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

---

### Task 2: Settings

**Files:**
- Create: `src/core/config.py`
- Test: `tests/unit/test_config.py`, `tests/conftest.py`

**Step 1: Write the failing test**

```python
# tests/unit/test_config.py
from pydantic import SecretStr, ValidationError
from pytest import raises

from src.core.config import Settings

_VALID = {
    "database_url": "postgresql+asyncpg://user:pw@localhost/db",
    "redis_url": "redis://localhost:6379/0",
    "jwt_signing_key": "k" * 32,
    "hash_salt": "s" * 16,
}


def test__settings__loads_defaults() -> None:
    settings = Settings(_env_file=None, **_VALID)

    assert settings.access_ttl_seconds == 900
    assert settings.refresh_ttl_days == 30
    assert settings.refresh_grace_seconds == 5
    assert settings.principal_cache_ttl_seconds == 30
    assert settings.environment == "local"
    assert isinstance(settings.jwt_signing_key, SecretStr)


def test__settings__rejects_short_signing_key() -> None:
    with raises(ValidationError):
        Settings(_env_file=None, **{**_VALID, "jwt_signing_key": "short"})


def test__settings__requires_database_url() -> None:
    values = {key: value for key, value in _VALID.items() if key != "database_url"}
    with raises(ValidationError):
        Settings(_env_file=None, **values)
```

**Step 2: Run test to verify it fails**

Run: `uv run pytest tests/unit/test_config.py`
Expected: FAIL with `ModuleNotFoundError: No module named 'src.core.config'`.

**Step 3: Write minimal implementation**

```python
# src/core/config.py
from datetime import timedelta
from functools import lru_cache

from pydantic import SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_MIN_SECRET_LENGTH = 32
_MIN_SALT_LENGTH = 16


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    environment: str = "local"
    database_url: str
    redis_url: str
    frontend_base_url: str = "http://localhost:3000"

    jwt_signing_key: SecretStr
    jwt_kid: str = "k1"
    hash_salt: SecretStr

    access_ttl_seconds: int = 900
    refresh_ttl_days: int = 30
    refresh_grace_seconds: int = 5
    password_reset_ttl_minutes: int = 60
    email_verify_ttl_hours: int = 24
    trainer_setup_ttl_hours: int = 24
    principal_cache_ttl_seconds: int = 30

    argon2_time_cost: int = 3
    argon2_memory_cost_kib: int = 65536
    argon2_parallelism: int = 4
    hashing_concurrency: int = 4

    @field_validator("jwt_signing_key")
    @classmethod
    def _check_signing_key(cls, secret: SecretStr) -> SecretStr:
        if len(secret.get_secret_value()) < _MIN_SECRET_LENGTH:
            raise ValueError(f"must be at least {_MIN_SECRET_LENGTH} characters")
        return secret

    @field_validator("hash_salt")
    @classmethod
    def _check_salt(cls, secret: SecretStr) -> SecretStr:
        if len(secret.get_secret_value()) < _MIN_SALT_LENGTH:
            raise ValueError(f"must be at least {_MIN_SALT_LENGTH} characters")
        return secret

    @property
    def access_ttl(self) -> timedelta:
        return timedelta(seconds=self.access_ttl_seconds)

    @property
    def refresh_ttl(self) -> timedelta:
        return timedelta(days=self.refresh_ttl_days)

    @property
    def docs_enabled(self) -> bool:
        return self.environment != "production"


@lru_cache
def get_settings() -> Settings:
    return Settings()
```

Add shared settings fixture (cheap Argon2 parameters so tests are fast):

```python
# tests/conftest.py
from datetime import UTC, datetime

from pytest import fixture

from src.core.config import Settings
from tests.fakes.clock import FrozenClock

STRONG_PASSWORD = "correct-horse-battery-staple-91"
START = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)


@fixture
def settings() -> Settings:
    return Settings(
        _env_file=None,
        environment="test",
        database_url="postgresql+asyncpg://unused:unused@localhost/unused",
        redis_url="redis://localhost:6379/0",
        jwt_signing_key="k" * 32,
        hash_salt="s" * 16,
        argon2_time_cost=1,
        argon2_memory_cost_kib=8,
        argon2_parallelism=1,
    )


@fixture
def clock() -> FrozenClock:
    return FrozenClock(START)
```

(`tests/fakes/clock.py` is created in Task 3; Step 4 below is run after Task 3 Step 3 if you hit the import. Run the config tests with `-p no:cacheprovider --noconftest` until then: `uv run pytest tests/unit/test_config.py --noconftest`.)

**Step 4: Run test to verify it passes**

Run: `uv run pytest tests/unit/test_config.py --noconftest`
Expected: PASS (3 passed).

**Step 5: Commit**

```bash
git add src/core/config.py tests
git commit -m "feat(core): add env-driven settings" -m "Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

---

### Task 3: Ports, clock, request context, in-memory fakes

**Files:**
- Create: `src/core/ports.py`, `src/core/clock.py`, `src/core/context.py`
- Create: `tests/fakes/clock.py`, `tests/fakes/queue.py`, `tests/fakes/email.py`
- Test: `tests/unit/test_clock.py`, `tests/unit/test_job_queue_fake.py`

**Step 1: Write the failing tests**

```python
# tests/unit/test_clock.py
from datetime import UTC, datetime, timedelta

from src.core.clock import SystemClock
from tests.fakes.clock import FrozenClock

_START = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)


def test__frozen_clock__advances_by_delta() -> None:
    clock = FrozenClock(_START)

    clock.advance(timedelta(minutes=15, seconds=1))

    assert clock.now() == _START + timedelta(minutes=15, seconds=1)


def test__system_clock__returns_timezone_aware_utc() -> None:
    assert SystemClock().now().tzinfo is UTC
```

```python
# tests/unit/test_job_queue_fake.py
from src.core.ports import JobName
from tests.fakes.queue import InMemoryJobQueue, QueuedJob


async def test__job_queue_fake__flush_moves_pending_to_sent() -> None:
    queue = InMemoryJobQueue()
    queue.enqueue_after_commit(JobName.SEND_PASSWORD_RESET, job_id="j1", ott_id="o1")

    assert queue.sent == []
    await queue.flush()

    assert queue.sent == [QueuedJob(JobName.SEND_PASSWORD_RESET, "j1", {"ott_id": "o1"})]


async def test__job_queue_fake__discard_drops_pending() -> None:
    queue = InMemoryJobQueue()
    queue.enqueue_after_commit(JobName.SEND_PASSWORD_RESET, job_id="j1", ott_id="o1")

    queue.discard()
    await queue.flush()

    assert queue.sent == []
```

**Step 2: Run test to verify it fails**

Run: `uv run pytest tests/unit/test_clock.py tests/unit/test_job_queue_fake.py`
Expected: FAIL with `ModuleNotFoundError` (`src.core.clock`, `tests.fakes.clock`).

**Step 3: Write minimal implementation**

```python
# src/core/ports.py
from datetime import datetime
from enum import StrEnum
from typing import Protocol


class Clock(Protocol):
    def now(self) -> datetime: ...


class JobName(StrEnum):
    SEND_PASSWORD_RESET = "send_password_reset"
    SEND_VERIFICATION_EMAIL = "send_verification_email"


class JobQueue(Protocol):
    """Buffers jobs until the surrounding transaction commits (BR-015, architect section 4)."""

    def enqueue_after_commit(self, job: JobName, *, job_id: str, **kwargs: str | int) -> None: ...

    async def flush(self) -> None: ...

    def discard(self) -> None: ...


class EmailTemplate(StrEnum):
    PASSWORD_RESET = "password_reset"
    EMAIL_VERIFICATION = "email_verification"


class EmailDeliveryError(Exception):
    """Raised by an EmailSender when delivery failed and a retry may succeed."""


class EmailSender(Protocol):
    async def send(self, *, to: str, template: EmailTemplate, link: str) -> None: ...
```

```python
# src/core/clock.py
from datetime import UTC, datetime


class SystemClock:
    """The only place in the code base allowed to read the wall clock (BR-014)."""

    def now(self) -> datetime:
        return datetime.now(UTC)
```

```python
# src/core/context.py
from dataclasses import dataclass


@dataclass(frozen=True)
class RequestContext:
    ip: str
    ip_hash: str | None
    ua_hash: str | None
    request_id: str | None
```

```python
# tests/fakes/clock.py
from datetime import datetime, timedelta


class FrozenClock:
    def __init__(self, start: datetime) -> None:
        self._now = start

    def now(self) -> datetime:
        return self._now

    def advance(self, delta: timedelta) -> None:
        self._now += delta
```

```python
# tests/fakes/queue.py
from dataclasses import dataclass, field

from src.core.ports import JobName


@dataclass(frozen=True)
class QueuedJob:
    job: JobName
    job_id: str
    kwargs: dict[str, str | int]


@dataclass
class InMemoryJobQueue:
    pending: list[QueuedJob] = field(default_factory=list)
    sent: list[QueuedJob] = field(default_factory=list)

    def enqueue_after_commit(self, job: JobName, *, job_id: str, **kwargs: str | int) -> None:
        self.pending.append(QueuedJob(job, job_id, dict(kwargs)))

    async def flush(self) -> None:
        self.sent.extend(self.pending)
        self.pending.clear()

    def discard(self) -> None:
        self.pending.clear()
```

```python
# tests/fakes/email.py
from dataclasses import dataclass, field

from src.core.ports import EmailDeliveryError, EmailTemplate


@dataclass(frozen=True)
class SentEmail:
    to: str
    template: EmailTemplate
    link: str


@dataclass
class RecordingEmailSender:
    fail_times: int = 0
    sent: list[SentEmail] = field(default_factory=list)

    async def send(self, *, to: str, template: EmailTemplate, link: str) -> None:
        if self.fail_times > 0:
            self.fail_times -= 1
            raise EmailDeliveryError("simulated failure")
        self.sent.append(SentEmail(to, template, link))
```

**Step 4: Run test to verify it passes**

Run: `uv run pytest tests/unit`
Expected: PASS (config tests now also run with the shared `conftest.py`).

**Step 5: Commit**

```bash
git add src/core tests
git commit -m "feat(core): add Clock, JobQueue and EmailSender ports with in-memory fakes" -m "Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

---

### Task 4: Error catalogue, envelope handlers, request-id middleware

**Files:**
- Create: `src/core/errors.py`, `src/api/errors.py`, `src/api/middleware.py`, `src/api/v1/common/schemas.py`, `src/models/enums.py`
- Test: `tests/unit/test_errors.py`, `tests/unit/test_error_handlers.py`

`ErrorCode` here is the executable source of truth for the error catalogue (spec section "Error code catalogue"); Task 21 records that in the spec.

**Step 1: Write the failing tests**

```python
# tests/unit/test_errors.py
from http import HTTPStatus

from pytest import mark

from src.core.errors import DomainError, ErrorCode, status_for

_EXPECTED_COUNT = 39


def test__error_code__catalogue_size_is_stable() -> None:
    assert len(ErrorCode) == _EXPECTED_COUNT


def test__error_code__every_code_has_an_http_status() -> None:
    assert {code for code in ErrorCode if status_for(code) is None} == set()


@mark.parametrize(
    ("code", "status"),
    [
        (ErrorCode.VALIDATION_ERROR, HTTPStatus.UNPROCESSABLE_ENTITY),
        (ErrorCode.INVALID_CREDENTIALS, HTTPStatus.UNAUTHORIZED),
        (ErrorCode.REFRESH_REUSE_DETECTED, HTTPStatus.UNAUTHORIZED),
        (ErrorCode.PASSWORD_CHANGE_REQUIRED, HTTPStatus.FORBIDDEN),
        (ErrorCode.CONTEXT_NOT_LINKED, HTTPStatus.NOT_FOUND),
        (ErrorCode.EMAIL_TAKEN, HTTPStatus.CONFLICT),
        (ErrorCode.TOKEN_INVALID, HTTPStatus.BAD_REQUEST),
        (ErrorCode.WEAK_PASSWORD, HTTPStatus.UNPROCESSABLE_ENTITY),
        (ErrorCode.RATE_LIMITED, HTTPStatus.TOO_MANY_REQUESTS),
        (ErrorCode.NOT_AVAILABLE, HTTPStatus.BAD_GATEWAY),
        (ErrorCode.AUDIT_UNAVAILABLE, HTTPStatus.SERVICE_UNAVAILABLE),
        (ErrorCode.INTERNAL_ERROR, HTTPStatus.INTERNAL_SERVER_ERROR),
    ],
)
def test__error_code__maps_to_catalogue_status(code: ErrorCode, status: HTTPStatus) -> None:
    assert DomainError(code, "message").status == status
```

```python
# tests/unit/test_error_handlers.py
from http import HTTPStatus

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel, ConfigDict

from src.api.errors import register_exception_handlers
from src.api.middleware import request_id_middleware
from src.core.errors import DomainError, ErrorCode


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")
    password: str


def _build_app() -> FastAPI:
    app = FastAPI()
    app.middleware("http")(request_id_middleware)
    register_exception_handlers(app)

    @app.get("/domain")
    async def domain() -> None:
        raise DomainError(ErrorCode.CONTEXT_NOT_LINKED, "No active link.")

    @app.get("/limited")
    async def limited() -> None:
        raise DomainError(ErrorCode.RATE_LIMITED, "Slow down.", headers={"Retry-After": "7"})

    @app.post("/body")
    async def body(payload: _Body) -> None: ...

    @app.get("/boom")
    async def boom() -> None:
        raise RuntimeError("secret internal detail")

    return app


async def _client() -> AsyncClient:
    return AsyncClient(
        transport=ASGITransport(app=_build_app(), raise_app_exceptions=False),
        base_url="http://test",
    )


async def test__domain_error__renders_envelope_with_request_id() -> None:
    async with await _client() as client:
        response = await client.get("/domain", headers={"X-Request-Id": "req-12345678"})

    assert response.status_code == HTTPStatus.NOT_FOUND
    assert response.headers["X-Request-Id"] == "req-12345678"
    assert response.json() == {
        "status_code": 404,
        "error": "Not Found",
        "error_code": "CONTEXT_NOT_LINKED",
        "message": "No active link.",
        "details": None,
        "request_id": "req-12345678",
    }


async def test__rate_limited__sets_retry_after_header() -> None:
    async with await _client() as client:
        response = await client.get("/limited")

    assert response.status_code == HTTPStatus.TOO_MANY_REQUESTS
    assert response.headers["Retry-After"] == "7"


async def test__validation_error__does_not_echo_input() -> None:
    async with await _client() as client:
        response = await client.post("/body", json={"password": "hunter2-hunter2", "extra": 1})

    body = response.json()
    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert body["error_code"] == "VALIDATION_ERROR"
    assert body["details"] == [
        {"field": "extra", "message": "Extra inputs are not permitted", "code": "extra_forbidden"}
    ]
    assert "hunter2" not in response.text


async def test__unhandled_error__is_generic_500() -> None:
    async with await _client() as client:
        response = await client.get("/boom")

    body = response.json()
    assert response.status_code == HTTPStatus.INTERNAL_SERVER_ERROR
    assert body["error_code"] == "INTERNAL_ERROR"
    assert "secret internal detail" not in response.text
    assert response.headers["X-Request-Id"]


async def test__request_id_middleware__replaces_malformed_inbound_id() -> None:
    async with await _client() as client:
        response = await client.get("/domain", headers={"X-Request-Id": "bad id\twith space"})

    assert response.headers["X-Request-Id"] != "bad id\twith space"
    assert response.json()["request_id"] == response.headers["X-Request-Id"]
```

**Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/unit/test_errors.py tests/unit/test_error_handlers.py`
Expected: FAIL with `ModuleNotFoundError: src.core.errors`.

**Step 3: Write minimal implementation**

```python
# src/core/errors.py
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from http import HTTPStatus


class ErrorCode(StrEnum):
    VALIDATION_ERROR = "VALIDATION_ERROR"
    INVALID_CREDENTIALS = "INVALID_CREDENTIALS"
    UNAUTHENTICATED = "UNAUTHENTICATED"
    REFRESH_INVALID = "REFRESH_INVALID"
    REFRESH_REUSE_DETECTED = "REFRESH_REUSE_DETECTED"
    IMPERSONATION_EXPIRED = "IMPERSONATION_EXPIRED"
    PASSWORD_CHANGE_REQUIRED = "PASSWORD_CHANGE_REQUIRED"
    FORBIDDEN = "FORBIDDEN"
    IMPERSONATION_FORBIDDEN = "IMPERSONATION_FORBIDDEN"
    CANNOT_IMPERSONATE_ADMIN = "CANNOT_IMPERSONATE_ADMIN"
    CHILD_CANNOT_REDEEM = "CHILD_CANNOT_REDEEM"
    CHILD_FORBIDDEN = "CHILD_FORBIDDEN"
    LINK_EMAIL_MISMATCH = "LINK_EMAIL_MISMATCH"
    EMAIL_NOT_VERIFIED = "EMAIL_NOT_VERIFIED"
    NOT_FOUND = "NOT_FOUND"
    SHARE_LINK_INVALID = "SHARE_LINK_INVALID"
    CONTEXT_NOT_LINKED = "CONTEXT_NOT_LINKED"
    EMAIL_TAKEN = "EMAIL_TAKEN"
    SLUG_TAKEN = "SLUG_TAKEN"
    ACCOUNT_EXISTS = "ACCOUNT_EXISTS"
    WRONG_LINK_KIND = "WRONG_LINK_KIND"
    COACH_ALREADY_ASSIGNED = "COACH_ALREADY_ASSIGNED"
    DUPLICATE_PLAYER = "DUPLICATE_PLAYER"
    ACTIVE_COMMITMENTS = "ACTIVE_COMMITMENTS"
    APPROVAL_NOT_PENDING = "APPROVAL_NOT_PENDING"
    USERNAME_TAKEN = "USERNAME_TAKEN"
    USER_ERASED = "USER_ERASED"
    ALREADY_ERASED = "ALREADY_ERASED"
    INVALID_STATE_TRANSITION = "INVALID_STATE_TRANSITION"
    TOKEN_INVALID = "TOKEN_INVALID"
    INVALID_AGE = "INVALID_AGE"
    OVERLAPPING_WINDOWS = "OVERLAPPING_WINDOWS"
    WEAK_PASSWORD = "WEAK_PASSWORD"
    UPLOAD_REJECTED = "UPLOAD_REJECTED"
    IDEMPOTENCY_KEY_REUSED = "IDEMPOTENCY_KEY_REUSED"
    RATE_LIMITED = "RATE_LIMITED"
    NOT_AVAILABLE = "NOT_AVAILABLE"
    AUDIT_UNAVAILABLE = "AUDIT_UNAVAILABLE"
    INTERNAL_ERROR = "INTERNAL_ERROR"


@dataclass(frozen=True)
class ErrorDetailData:
    field: str | None
    message: str
    code: str | None = None


class DomainError(Exception):
    """One exception type for every contract-visible failure; the HTTP status derives from the code."""

    def __init__(
        self,
        code: ErrorCode,
        message: str,
        *,
        details: Sequence[ErrorDetailData] | Mapping[str, str] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details
        self.headers = dict(headers) if headers else {}

    @property
    def status(self) -> HTTPStatus:
        return _STATUS_BY_CODE[self.code]


def status_for(code: ErrorCode) -> HTTPStatus | None:
    return _STATUS_BY_CODE.get(code)


_STATUS_BY_CODE: dict[ErrorCode, HTTPStatus] = {
    ErrorCode.VALIDATION_ERROR: HTTPStatus.UNPROCESSABLE_ENTITY,
    ErrorCode.INVALID_CREDENTIALS: HTTPStatus.UNAUTHORIZED,
    ErrorCode.UNAUTHENTICATED: HTTPStatus.UNAUTHORIZED,
    ErrorCode.REFRESH_INVALID: HTTPStatus.UNAUTHORIZED,
    ErrorCode.REFRESH_REUSE_DETECTED: HTTPStatus.UNAUTHORIZED,
    ErrorCode.IMPERSONATION_EXPIRED: HTTPStatus.UNAUTHORIZED,
    ErrorCode.PASSWORD_CHANGE_REQUIRED: HTTPStatus.FORBIDDEN,
    ErrorCode.FORBIDDEN: HTTPStatus.FORBIDDEN,
    ErrorCode.IMPERSONATION_FORBIDDEN: HTTPStatus.FORBIDDEN,
    ErrorCode.CANNOT_IMPERSONATE_ADMIN: HTTPStatus.FORBIDDEN,
    ErrorCode.CHILD_CANNOT_REDEEM: HTTPStatus.FORBIDDEN,
    ErrorCode.CHILD_FORBIDDEN: HTTPStatus.FORBIDDEN,
    ErrorCode.LINK_EMAIL_MISMATCH: HTTPStatus.FORBIDDEN,
    ErrorCode.EMAIL_NOT_VERIFIED: HTTPStatus.FORBIDDEN,
    ErrorCode.NOT_FOUND: HTTPStatus.NOT_FOUND,
    ErrorCode.SHARE_LINK_INVALID: HTTPStatus.NOT_FOUND,
    ErrorCode.CONTEXT_NOT_LINKED: HTTPStatus.NOT_FOUND,
    ErrorCode.EMAIL_TAKEN: HTTPStatus.CONFLICT,
    ErrorCode.SLUG_TAKEN: HTTPStatus.CONFLICT,
    ErrorCode.ACCOUNT_EXISTS: HTTPStatus.CONFLICT,
    ErrorCode.WRONG_LINK_KIND: HTTPStatus.CONFLICT,
    ErrorCode.COACH_ALREADY_ASSIGNED: HTTPStatus.CONFLICT,
    ErrorCode.DUPLICATE_PLAYER: HTTPStatus.CONFLICT,
    ErrorCode.ACTIVE_COMMITMENTS: HTTPStatus.CONFLICT,
    ErrorCode.APPROVAL_NOT_PENDING: HTTPStatus.CONFLICT,
    ErrorCode.USERNAME_TAKEN: HTTPStatus.CONFLICT,
    ErrorCode.USER_ERASED: HTTPStatus.CONFLICT,
    ErrorCode.ALREADY_ERASED: HTTPStatus.CONFLICT,
    ErrorCode.INVALID_STATE_TRANSITION: HTTPStatus.CONFLICT,
    ErrorCode.TOKEN_INVALID: HTTPStatus.BAD_REQUEST,
    ErrorCode.INVALID_AGE: HTTPStatus.UNPROCESSABLE_ENTITY,
    ErrorCode.OVERLAPPING_WINDOWS: HTTPStatus.UNPROCESSABLE_ENTITY,
    ErrorCode.WEAK_PASSWORD: HTTPStatus.UNPROCESSABLE_ENTITY,
    ErrorCode.UPLOAD_REJECTED: HTTPStatus.UNPROCESSABLE_ENTITY,
    ErrorCode.IDEMPOTENCY_KEY_REUSED: HTTPStatus.UNPROCESSABLE_ENTITY,
    ErrorCode.RATE_LIMITED: HTTPStatus.TOO_MANY_REQUESTS,
    ErrorCode.NOT_AVAILABLE: HTTPStatus.BAD_GATEWAY,
    ErrorCode.AUDIT_UNAVAILABLE: HTTPStatus.SERVICE_UNAVAILABLE,
    ErrorCode.INTERNAL_ERROR: HTTPStatus.INTERNAL_SERVER_ERROR,
}
```

```python
# src/models/enums.py
from enum import StrEnum


class Role(StrEnum):
    SUPER_ADMIN = "super_admin"
    TRAINER = "trainer"
    COACH = "coach"
    PLAYER = "player"


class UserStatus(StrEnum):
    PENDING = "pending"
    ACTIVE = "active"
    INACTIVE = "inactive"
    DELETED = "deleted"


class OneTimeTokenPurpose(StrEnum):
    PASSWORD_RESET = "password_reset"
    EMAIL_VERIFY = "email_verify"
    TRAINER_SETUP = "trainer_setup"
    EMAIL_CHANGE = "email_change"
```

```python
# src/api/v1/common/schemas.py
from typing import Annotated, Generic, TypeVar

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from src.core.errors import ErrorCode
from src.models.enums import Role, UserStatus

__all__ = [
    "CursorPage", "ErrorDetail", "ErrorResponse", "HexColour", "Password", "Role",
    "StrictRequest", "Timezone", "UserStatus",
]

T = TypeVar("T")

Password = Annotated[str, Field(min_length=12, max_length=128)]
Timezone = Annotated[str, Field(max_length=64, examples=["Europe/Minsk"])]
HexColour = Annotated[str, StringConstraints(pattern=r"^#[0-9A-Fa-f]{6}$")]


class StrictRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class CursorPage(BaseModel, Generic[T]):
    items: list[T]
    next_cursor: str | None


class ErrorDetail(BaseModel):
    field: str | None = None
    message: str
    code: str | None = None


class ErrorResponse(BaseModel):
    status_code: int
    error: str
    error_code: ErrorCode
    message: str
    details: list[ErrorDetail] | dict[str, str] | None = None
    request_id: str
```

```python
# src/api/middleware.py
from re import compile as re_compile
from uuid import uuid4

from fastapi import Request, Response
from starlette.middleware.base import RequestResponseEndpoint
from structlog.contextvars import bind_contextvars, clear_contextvars

REQUEST_ID_HEADER = "X-Request-Id"
_VALID_REQUEST_ID = re_compile(r"^[A-Za-z0-9-]{8,64}$")


async def request_id_middleware(request: Request, call_next: RequestResponseEndpoint) -> Response:
    inbound = request.headers.get(REQUEST_ID_HEADER, "")
    request_id = inbound if _VALID_REQUEST_ID.match(inbound) else uuid4().hex
    request.state.request_id = request_id
    clear_contextvars()
    bind_contextvars(request_id=request_id)
    response = await call_next(request)
    response.headers[REQUEST_ID_HEADER] = request_id
    return response
```

```python
# src/api/errors.py
from http import HTTPStatus

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from structlog import get_logger

from src.api.middleware import REQUEST_ID_HEADER
from src.api.v1.common.schemas import ErrorDetail, ErrorResponse
from src.core.errors import DomainError, ErrorCode, ErrorDetailData

_logger = get_logger(__name__)
_HTTP_FALLBACK_CODES = {
    HTTPStatus.UNAUTHORIZED: ErrorCode.UNAUTHENTICATED,
    HTTPStatus.FORBIDDEN: ErrorCode.FORBIDDEN,
    HTTPStatus.NOT_FOUND: ErrorCode.NOT_FOUND,
    HTTPStatus.UNPROCESSABLE_ENTITY: ErrorCode.VALIDATION_ERROR,
}


def register_exception_handlers(app: FastAPI) -> None:
    app.add_exception_handler(DomainError, _handle_domain_error)
    app.add_exception_handler(RequestValidationError, _handle_validation_error)
    app.add_exception_handler(StarletteHTTPException, _handle_http_exception)
    app.add_exception_handler(Exception, _handle_unexpected)


async def _handle_domain_error(request: Request, exc: Exception) -> JSONResponse:
    if not isinstance(exc, DomainError):
        raise exc
    details: list[ErrorDetail] | dict[str, str] | None
    if exc.details is None:
        details = None
    elif isinstance(exc.details, dict):
        details = dict(exc.details)
    else:
        details = [_to_detail(item) for item in exc.details if isinstance(item, ErrorDetailData)]
    return _render(request, exc.status, exc.code, exc.message, details, exc.headers)


async def _handle_validation_error(request: Request, exc: Exception) -> JSONResponse:
    if not isinstance(exc, RequestValidationError):
        raise exc
    # Never echo `input`: it may contain a password.
    details = [
        ErrorDetail(
            field=".".join(str(part) for part in error["loc"][1:]) or None,
            message=str(error["msg"]),
            code=str(error["type"]),
        )
        for error in exc.errors()
    ]
    return _render(
        request, HTTPStatus.UNPROCESSABLE_ENTITY, ErrorCode.VALIDATION_ERROR,
        "Request validation failed.", details, {},
    )


async def _handle_http_exception(request: Request, exc: Exception) -> JSONResponse:
    if not isinstance(exc, StarletteHTTPException):
        raise exc
    status = HTTPStatus(exc.status_code)
    code = _HTTP_FALLBACK_CODES.get(status, ErrorCode.INTERNAL_ERROR)
    return _render(request, status, code, status.phrase, None, dict(exc.headers or {}))


async def _handle_unexpected(request: Request, exc: Exception) -> JSONResponse:
    _logger.error("request.unhandled_error", exc_info=exc)
    return _render(
        request, HTTPStatus.INTERNAL_SERVER_ERROR, ErrorCode.INTERNAL_ERROR,
        "Internal server error.", None, {},
    )


def _to_detail(item: ErrorDetailData) -> ErrorDetail:
    return ErrorDetail(field=item.field, message=item.message, code=item.code)


def _render(
    request: Request,
    status: HTTPStatus,
    code: ErrorCode,
    message: str,
    details: list[ErrorDetail] | dict[str, str] | None,
    headers: dict[str, str],
) -> JSONResponse:
    request_id = str(getattr(request.state, "request_id", "unknown"))
    body = ErrorResponse(
        status_code=status.value, error=status.phrase, error_code=code,
        message=message, details=details, request_id=request_id,
    )
    return JSONResponse(
        status_code=status.value,
        content=body.model_dump(mode="json"),
        headers={**headers, REQUEST_ID_HEADER: request_id},
    )
```

For the generic 500 the middleware never runs (Starlette's `ServerErrorMiddleware` sits outside it), so `request.state.request_id` may be unset; `_render` falls back to `"unknown"` and the test only asserts the header is non-empty. Keep that behaviour.

**Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/unit/test_errors.py tests/unit/test_error_handlers.py && uv run mypy src tests`
Expected: PASS. If mypy rejects `add_exception_handler` handler types, keep the `Exception`-typed signatures above (they are why the `isinstance` guards exist).

**Step 5: Commit**

```bash
git add src tests
git commit -m "feat(api): add error catalogue, envelope handlers and request-id middleware" -m "Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

---

### Task 5: Structured logging with PII redaction

**Files:**
- Create: `src/core/logging.py`
- Test: `tests/unit/test_logging.py`

**Step 1: Write the failing test**

```python
# tests/unit/test_logging.py
from src.core.logging import redact_pii


def test__redact_pii__masks_sensitive_keys_recursively() -> None:
    event = {
        "event": "login",
        "email": "player@example.com",
        "Authorization": "Bearer abc",
        "nested": {"phone": "123", "keep": "visible", "items": [{"refresh_token": "t"}]},
        "user_id": "<USER_ID>",
    }

    assert redact_pii(None, "info", event) == {
        "event": "login",
        "email": "[REDACTED]",
        "Authorization": "[REDACTED]",
        "nested": {"phone": "[REDACTED]", "keep": "visible", "items": [{"refresh_token": "[REDACTED]"}]},
        "user_id": "<USER_ID>",
    }
```

**Step 2: Run:** `uv run pytest tests/unit/test_logging.py` — Expected: FAIL `ModuleNotFoundError`.

**Step 3: Implement**

```python
# src/core/logging.py
from collections.abc import Mapping, MutableMapping, Sequence
from logging import basicConfig, getLevelName

from structlog import configure, make_filtering_bound_logger
from structlog.contextvars import merge_contextvars
from structlog.processors import JSONRenderer, StackInfoRenderer, TimeStamper, format_exc_info

_REDACTED = "[REDACTED]"
_SENSITIVE_KEYS = frozenset({
    "email", "phone", "password", "new_password", "current_password", "token",
    "access_token", "refresh_token", "authorization", "birth_date", "first_name", "last_name",
})


def configure_logging(level: str = "INFO") -> None:
    basicConfig(level=level, format="%(message)s")
    configure(
        processors=[
            merge_contextvars,
            TimeStamper(fmt="iso", utc=True),
            StackInfoRenderer(),
            format_exc_info,
            redact_pii,
            JSONRenderer(),
        ],
        wrapper_class=make_filtering_bound_logger(getLevelName(level)),
        cache_logger_on_first_use=True,
    )


def redact_pii(
    _logger: object, _method: str, event_dict: MutableMapping[str, object]
) -> MutableMapping[str, object]:
    return {key: _redact_value(key, value) for key, value in event_dict.items()}


def _redact_value(key: str, value: object) -> object:
    if key.lower() in _SENSITIVE_KEYS:
        return _REDACTED
    if isinstance(value, Mapping):
        return {str(inner_key): _redact_value(str(inner_key), inner) for inner_key, inner in value.items()}
    if isinstance(value, Sequence) and not isinstance(value, str | bytes):
        return [_redact_value("", item) for item in value]
    return value
```

**Step 4: Run:** `uv run pytest tests/unit/test_logging.py && uv run mypy src` — Expected: PASS.

**Step 5: Commit**

```bash
git add src/core/logging.py tests/unit/test_logging.py
git commit -m "feat(core): add structlog configuration with PII redaction" -m "Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

---

### Task 6: DB base, engine, UnitOfWork, Postgres test fixtures

**Files:**
- Create: `src/db/base.py`, `src/db/session.py`
- Create: `tests/integration/conftest.py`
- Test: `tests/integration/test_unit_of_work.py`

**Step 1: Write the failing test**

```python
# tests/integration/test_unit_of_work.py
from pytest import mark, raises
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from src.core.ports import JobName
from src.db.session import UnitOfWork
from tests.fakes.queue import InMemoryJobQueue

pytestmark = mark.integration


async def test__unit_of_work__flushes_jobs_after_commit(raw_engine: AsyncEngine) -> None:
    queue = InMemoryJobQueue()
    async with AsyncSession(raw_engine) as session:
        uow = UnitOfWork(session, queue)
        async with uow.begin():
            await session.execute(text("SELECT 1"))
            queue.enqueue_after_commit(JobName.SEND_PASSWORD_RESET, job_id="j1", ott_id="o1")
            assert queue.sent == []

    assert [job.job_id for job in queue.sent] == ["j1"]


async def test__unit_of_work__discards_jobs_on_rollback(raw_engine: AsyncEngine) -> None:
    queue = InMemoryJobQueue()
    async with AsyncSession(raw_engine) as session:
        uow = UnitOfWork(session, queue)
        with raises(RuntimeError):
            async with uow.begin():
                queue.enqueue_after_commit(JobName.SEND_PASSWORD_RESET, job_id="j1", ott_id="o1")
                raise RuntimeError("boom")

    assert queue.sent == []
    assert queue.pending == []
```

**Step 2: Run:** `uv run pytest tests/integration/test_unit_of_work.py` — Expected: FAIL (`raw_engine` fixture and `src.db.session` missing).

**Step 3: Implement**

```python
# src/db/base.py
from sqlalchemy import MetaData
from sqlalchemy.orm import DeclarativeBase

NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)
```

```python
# src/db/session.py
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from src.core.ports import JobQueue

SessionFactory = Callable[[], AbstractAsyncContextManager[AsyncSession]]


def create_engine(database_url: str) -> AsyncEngine:
    return create_async_engine(database_url, pool_pre_ping=True)


def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    # expire_on_commit=False: objects stay usable after commit (no implicit lazy IO in async code).
    return async_sessionmaker(engine, expire_on_commit=False)


class UnitOfWork:
    """Owns the transaction; flushes buffered jobs only after a successful commit."""

    def __init__(self, session: AsyncSession, queue: JobQueue) -> None:
        self._session = session
        self._queue = queue

    @property
    def session(self) -> AsyncSession:
        return self._session

    @asynccontextmanager
    async def begin(self) -> AsyncIterator[AsyncSession]:
        try:
            async with self._session.begin():
                yield self._session
        except BaseException:
            self._queue.discard()
            raise
        await self._queue.flush()
```

```python
# tests/integration/conftest.py
from collections.abc import AsyncIterator, Iterator
from os import environ

from pytest import MonkeyPatch, fixture
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from testcontainers.postgres import PostgresContainer

APP_ROLE = "app_rw"


@fixture(scope="session")
def postgres_url() -> Iterator[str]:
    # driver=None returns a plain `postgresql://` URL; asyncpg is selected below.
    with PostgresContainer("postgres:16", driver=None) as container:
        yield container.get_connection_url().replace("postgresql://", "postgresql+asyncpg://", 1)


@fixture(scope="session")
async def raw_engine(postgres_url: str) -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(postgres_url)
    yield engine
    await engine.dispose()
```

If `PostgresContainer(..., driver=None)` is rejected by the installed `testcontainers`, look up its signature with `context7` and keep the same observable behaviour (an asyncpg URL).

**Step 4: Run:** `uv run pytest tests/integration/test_unit_of_work.py` — Expected: PASS (first run pulls `postgres:16`; needs Docker).

**Step 5: Commit**

```bash
git add src/db tests/integration
git commit -m "feat(db): add declarative base, async engine and UnitOfWork with after-commit job flush" -m "Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

---

### Task 7: Identity models and the first migration

**Files:**
- Create: `src/models/identity.py`, `src/models/audit.py`
- Create: `alembic.ini`, `src/db/migrations/env.py`, `src/db/migrations/script.py.mako`, `src/db/migrations/versions/0001_identity_core.py`
- Modify: `tests/integration/conftest.py` (migrated engine + per-test session)
- Test: `tests/integration/test_migrations.py`

Scope of the schema: `users`, `profiles`, `refresh_tokens`, `one_time_tokens`, `audit_log` (D-02, D-03, architect sections 1-3 and 5). `refresh_tokens.trainer_id` references `users(id)` because a trainer's tenant id is the trainer's user id (`trainer_profiles` arrives in P2). `refresh_tokens.successor_id` is a plan addition: the grace path must check that the successor is still unconsumed.

**Step 1: Write the failing test**

```python
# tests/integration/test_migrations.py
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from pytest import mark, raises
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

from src.db.base import Base
from src.models import audit, identity  # noqa: F401  (register tables on Base.metadata)
from tests.integration.conftest import APP_ROLE

pytestmark = mark.integration

_EXPECTED_TABLES = {"users", "profiles", "refresh_tokens", "one_time_tokens", "audit_log"}
_INSERT_USER = text(
    "INSERT INTO users (id, email, password_hash, role, status) "
    "VALUES (gen_random_uuid(), :email, 'x', 'player', 'active')"
)


async def test__migration__creates_expected_tables(migrated_engine: AsyncEngine) -> None:
    async with migrated_engine.connect() as connection:
        rows = await connection.execute(
            text("SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'")
        )
        assert _EXPECTED_TABLES <= {row[0] for row in rows}


async def test__migration__matches_orm_metadata(migrated_engine: AsyncEngine) -> None:
    def diff(sync_connection: object) -> list[object]:
        context = MigrationContext.configure(sync_connection)  # type: ignore[arg-type]
        return list(compare_metadata(context, Base.metadata))

    async with migrated_engine.connect() as connection:
        assert await connection.run_sync(diff) == []


async def test__users__email_is_unique_case_insensitively(migrated_engine: AsyncEngine) -> None:
    async with migrated_engine.connect() as connection:
        transaction = await connection.begin()
        await connection.execute(_INSERT_USER, {"email": "Player@Example.com"})
        with raises(IntegrityError):
            await connection.execute(_INSERT_USER, {"email": "player@example.COM"})
        await transaction.rollback()


async def test__audit_log__app_role_cannot_update_or_delete(migrated_engine: AsyncEngine) -> None:
    async with migrated_engine.connect() as connection:
        transaction = await connection.begin()
        await connection.execute(text(f"SET LOCAL ROLE {APP_ROLE}"))
        await connection.execute(
            text("INSERT INTO audit_log (id, action, target_type) VALUES (gen_random_uuid(), 'a', 't')")
        )
        with raises(DBAPIError):
            await connection.execute(text("UPDATE audit_log SET action = 'b'"))
        await transaction.rollback()
```

**Step 2: Run:** `uv run pytest tests/integration/test_migrations.py` — Expected: FAIL (`migrated_engine` fixture and models missing).

**Step 3: Implement**

```python
# src/models/identity.py
from datetime import datetime
from uuid import UUID, uuid7

from sqlalchemy import Boolean, DateTime, Enum, ForeignKey, Index, LargeBinary, String, func, text
from sqlalchemy.dialects.postgresql import CITEXT, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from src.db.base import Base
from src.models.enums import OneTimeTokenPurpose, Role, UserStatus


def _values(enum_cls: type[Role] | type[UserStatus] | type[OneTimeTokenPurpose]) -> list[str]:
    return [member.value for member in enum_cls]


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class User(TimestampMixin, Base):
    __tablename__ = "users"
    __table_args__ = (Index("ix_users_role_status", "role", "status"),)

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid7)
    email: Mapped[str] = mapped_column(CITEXT, unique=True)
    username: Mapped[str | None] = mapped_column(CITEXT, unique=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    role: Mapped[Role] = mapped_column(
        Enum(Role, name="role", native_enum=False, length=32, values_callable=_values, create_constraint=True)
    )
    status: Mapped[UserStatus] = mapped_column(
        Enum(UserStatus, name="status", native_enum=False, length=32, values_callable=_values, create_constraint=True)
    )
    is_email_verified: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    must_change_password: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Profile(TimestampMixin, Base):
    __tablename__ = "profiles"

    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), primary_key=True)
    first_name: Mapped[str] = mapped_column(String(100))
    last_name: Mapped[str] = mapped_column(String(100))
    phone: Mapped[str | None] = mapped_column(String(32))
    avatar_key: Mapped[str | None] = mapped_column(String(255))
    school: Mapped[str | None] = mapped_column(String(255))
    timezone: Mapped[str] = mapped_column(String(64), server_default=text("'UTC'"))


class RefreshToken(TimestampMixin, Base):
    __tablename__ = "refresh_tokens"
    __table_args__ = (
        Index("ix_refresh_family_open", "family_id", postgresql_where=text("revoked_at IS NULL")),
        Index("ix_refresh_tokens_user_id", "user_id"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid7)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    family_id: Mapped[UUID]
    trainer_id: Mapped[UUID | None] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    successor_id: Mapped[UUID | None] = mapped_column(ForeignKey("refresh_tokens.id", ondelete="RESTRICT"))
    grace_ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary)
    ua_hash: Mapped[str | None] = mapped_column(String(64))
    ip_hash: Mapped[str | None] = mapped_column(String(64))


class OneTimeToken(TimestampMixin, Base):
    __tablename__ = "one_time_tokens"
    __table_args__ = (
        Index(
            "ix_ott_user_purpose_open", "user_id", "purpose", postgresql_where=text("used_at IS NULL")
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid7)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    purpose: Mapped[OneTimeTokenPurpose] = mapped_column(
        Enum(OneTimeTokenPurpose, name="purpose", native_enum=False, length=32,
             values_callable=_values, create_constraint=True)
    )
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    payload: Mapped[dict[str, str] | None] = mapped_column(JSONB)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
```

```python
# src/models/audit.py
from datetime import datetime
from uuid import UUID, uuid7

from sqlalchemy import DateTime, Index, String, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from src.db.base import Base


class AuditLog(Base):
    """Append-only; no foreign keys by design (architect section 3). `metadata` holds ids and field names only."""

    __tablename__ = "audit_log"
    __table_args__ = (
        Index("ix_audit_log_target", "target_type", "target_id", "occurred_at"),
        Index("ix_audit_log_actor", "actor_user_id", "occurred_at"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid7)
    actor_user_id: Mapped[UUID | None]
    act_user_id: Mapped[UUID | None]
    action: Mapped[str] = mapped_column(String(64))
    target_type: Mapped[str] = mapped_column(String(64))
    target_id: Mapped[UUID | None]
    metadata_: Mapped[dict[str, str] | None] = mapped_column("metadata", JSONB)
    request_id: Mapped[str | None] = mapped_column(String(64))
    ip_hash: Mapped[str | None] = mapped_column(String(64))
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
```

```ini
# alembic.ini
[alembic]
script_location = src/db/migrations
prepend_sys_path = .
```

```python
# src/db/migrations/env.py
from asyncio import run

from alembic import context
from sqlalchemy import Connection
from sqlalchemy.ext.asyncio import create_async_engine

from src.core.config import get_settings
from src.db.base import Base
from src.models import audit, identity  # noqa: F401

target_metadata = Base.metadata


def _run_migrations(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=target_metadata, compare_type=True)
    with context.begin_transaction():
        context.run_migrations()


async def _run_async() -> None:
    engine = create_async_engine(get_settings().database_url)
    async with engine.connect() as connection:
        await connection.run_sync(_run_migrations)
    await engine.dispose()


def run_migrations_online() -> None:
    # Tests pass an open sync connection (Alembic async cookbook); the CLI builds its own engine.
    existing = context.config.attributes.get("connection")
    if existing is not None:
        _run_migrations(existing)
    else:
        run(_run_async())


run_migrations_online()
```

```
# src/db/migrations/script.py.mako
"""${message}

Revision ID: ${up_revision}
Revises: ${down_revision | comma,n}
"""
from alembic import op
import sqlalchemy as sa
${imports if imports else ""}

revision = ${repr(up_revision)}
down_revision = ${repr(down_revision)}
branch_labels = None
depends_on = None


def upgrade() -> None:
    ${upgrades if upgrades else "pass"}


def downgrade() -> None:
    ${downgrades if downgrades else "pass"}
```

```python
# src/db/migrations/versions/0001_identity_core.py
"""identity core: users, profiles, refresh_tokens, one_time_tokens, audit_log

Revision ID: 0001
Revises:
"""
from os import environ
from re import fullmatch

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

_ROLES = "'super_admin','trainer','coach','player'"
_STATUSES = "'pending','active','inactive','deleted'"
_PURPOSES = "'password_reset','email_verify','trainer_setup','email_change'"


def _timestamps() -> list[sa.Column[sa.DateTime]]:
    return [
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    ]


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS citext")

    op.create_table(
        "users",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("email", postgresql.CITEXT(), nullable=False),
        sa.Column("username", postgresql.CITEXT(), nullable=True),
        sa.Column("password_hash", sa.String(255), nullable=False),
        sa.Column("role", sa.String(32), nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("is_email_verified", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("must_change_password", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("last_login_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        *_timestamps(),
        sa.PrimaryKeyConstraint("id", name="pk_users"),
        sa.UniqueConstraint("email", name="uq_users_email"),
        sa.UniqueConstraint("username", name="uq_users_username"),
        sa.CheckConstraint(f"role IN ({_ROLES})", name="ck_users_role"),
        sa.CheckConstraint(f"status IN ({_STATUSES})", name="ck_users_status"),
    )
    op.create_index("ix_users_role_status", "users", ["role", "status"])

    op.create_table(
        "profiles",
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("first_name", sa.String(100), nullable=False),
        sa.Column("last_name", sa.String(100), nullable=False),
        sa.Column("phone", sa.String(32), nullable=True),
        sa.Column("avatar_key", sa.String(255), nullable=True),
        sa.Column("school", sa.String(255), nullable=True),
        sa.Column("timezone", sa.String(64), server_default=sa.text("'UTC'"), nullable=False),
        *_timestamps(),
        sa.PrimaryKeyConstraint("user_id", name="pk_profiles"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_profiles_user_id_users", ondelete="RESTRICT"),
    )

    op.create_table(
        "refresh_tokens",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("family_id", sa.Uuid(), nullable=False),
        sa.Column("trainer_id", sa.Uuid(), nullable=True),
        sa.Column("token_hash", sa.String(64), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("successor_id", sa.Uuid(), nullable=True),
        sa.Column("grace_ciphertext", sa.LargeBinary(), nullable=True),
        sa.Column("ua_hash", sa.String(64), nullable=True),
        sa.Column("ip_hash", sa.String(64), nullable=True),
        *_timestamps(),
        sa.PrimaryKeyConstraint("id", name="pk_refresh_tokens"),
        sa.UniqueConstraint("token_hash", name="uq_refresh_tokens_token_hash"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_refresh_tokens_user_id_users", ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["trainer_id"], ["users.id"], name="fk_refresh_tokens_trainer_id_users", ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["successor_id"], ["refresh_tokens.id"], name="fk_refresh_tokens_successor_id_refresh_tokens", ondelete="RESTRICT"),
    )
    op.create_index("ix_refresh_family_open", "refresh_tokens", ["family_id"], postgresql_where=sa.text("revoked_at IS NULL"))
    op.create_index("ix_refresh_tokens_user_id", "refresh_tokens", ["user_id"])

    op.create_table(
        "one_time_tokens",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("purpose", sa.String(32), nullable=False),
        sa.Column("token_hash", sa.String(64), nullable=False),
        sa.Column("payload", postgresql.JSONB(), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
        *_timestamps(),
        sa.PrimaryKeyConstraint("id", name="pk_one_time_tokens"),
        sa.UniqueConstraint("token_hash", name="uq_one_time_tokens_token_hash"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_one_time_tokens_user_id_users", ondelete="RESTRICT"),
        sa.CheckConstraint(f"purpose IN ({_PURPOSES})", name="ck_one_time_tokens_purpose"),
    )
    op.create_index("ix_ott_user_purpose_open", "one_time_tokens", ["user_id", "purpose"], postgresql_where=sa.text("used_at IS NULL"))

    op.create_table(
        "audit_log",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("actor_user_id", sa.Uuid(), nullable=True),
        sa.Column("act_user_id", sa.Uuid(), nullable=True),
        sa.Column("action", sa.String(64), nullable=False),
        sa.Column("target_type", sa.String(64), nullable=False),
        sa.Column("target_id", sa.Uuid(), nullable=True),
        sa.Column("metadata", postgresql.JSONB(), nullable=True),
        sa.Column("request_id", sa.String(64), nullable=True),
        sa.Column("ip_hash", sa.String(64), nullable=True),
        sa.Column("occurred_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_audit_log"),
    )
    op.create_index("ix_audit_log_target", "audit_log", ["target_type", "target_id", "occurred_at"])
    op.create_index("ix_audit_log_actor", "audit_log", ["actor_user_id", "occurred_at"])

    _grant_app_role()


def downgrade() -> None:
    for table in ("audit_log", "one_time_tokens", "refresh_tokens", "profiles", "users"):
        op.drop_table(table)


def _grant_app_role() -> None:
    """Application role: full DML everywhere except audit_log, which is INSERT/SELECT only."""
    role = environ.get("APP_DB_ROLE")
    if not role:
        return
    if fullmatch(r"[a-z_][a-z0-9_]{0,62}", role) is None:
        raise ValueError("APP_DB_ROLE must be a lower-case SQL identifier")
    quoted = op.get_bind().dialect.identifier_preparer.quote(role)
    op.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {quoted}")
    op.execute(f"REVOKE UPDATE, DELETE, TRUNCATE ON audit_log FROM {quoted}")
```

Add to `tests/integration/conftest.py`:

```python
from alembic.command import upgrade
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


@fixture(scope="session")
async def migrated_engine(raw_engine: AsyncEngine) -> AsyncIterator[AsyncEngine]:
    async with raw_engine.begin() as connection:
        await connection.execute(text(f"CREATE ROLE {APP_ROLE} NOLOGIN"))
    with MonkeyPatch.context() as patch:
        patch.setenv("APP_DB_ROLE", APP_ROLE)
        async with raw_engine.begin() as connection:
            config = Config("alembic.ini")
            config.attributes["connection"] = None  # replaced inside run_sync below
            await connection.run_sync(_upgrade, config)
    yield raw_engine


@fixture
async def db_session(migrated_engine: AsyncEngine) -> AsyncIterator[AsyncSession]:
    """A session joined to an outer transaction that is rolled back after the test.

    Rule for tests: touch this session only inside `async with session.begin()` (services do),
    or through tests.helpers.read(), so autobegin never collides with a later begin().
    """
    async with migrated_engine.connect() as connection:
        outer = await connection.begin()
        session = AsyncSession(bind=connection, join_transaction_mode="create_savepoint", expire_on_commit=False)
        try:
            yield session
        finally:
            await session.close()
            await outer.rollback()


def _upgrade(sync_connection: object, config: Config) -> None:
    config.attributes["connection"] = sync_connection
    upgrade(config, "head")
```

(`environ` import is unused in conftest; do not add it. `MonkeyPatch.context()` is the supported way to patch outside a test function.)

**Step 4: Run:** `uv run pytest tests/integration` — Expected: PASS (unit-of-work and migration tests). If `test__migration__matches_orm_metadata` reports a diff, fix the migration (not the test): the diff names the table or column.

Also verify the downgrade path once manually:
Run: `uv run python - <<'EOF'` is not needed; add this test to `test_migrations.py`:

```python
from alembic.command import downgrade, upgrade
from alembic.config import Config


async def test__migration__downgrade_then_upgrade_roundtrips(migrated_engine: AsyncEngine) -> None:
    async with migrated_engine.begin() as connection:
        config = Config("alembic.ini")
        await connection.run_sync(_roundtrip, config)


def _roundtrip(sync_connection: object, config: Config) -> None:
    config.attributes["connection"] = sync_connection
    downgrade(config, "base")
    upgrade(config, "head")
```

Run: `uv run pytest tests/integration/test_migrations.py` — Expected: PASS. (Runs in one transaction that commits; the schema ends identical.)

**Step 5: Commit**

```bash
git add src alembic.ini tests
git commit -m "feat(db): add identity models, audit_log and first Alembic migration" -m "Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

**Phase 0 checkpoint:** run the full gate with Docker (`uv run pytest`), then `/verify` (Standard tier).

---

# Phase 1: Auth core

### Task 8: PasswordHasher (Argon2id + policy)

**Files:**
- Create: `src/core/security.py`
- Test: `tests/unit/test_password_hasher.py`

**Step 1: Write the failing test**

```python
# tests/unit/test_password_hasher.py
from pytest import fixture, mark, raises

from src.core.errors import DomainError, ErrorCode
from src.core.security import PasswordHasher
from tests.conftest import STRONG_PASSWORD


@fixture
def hasher() -> PasswordHasher:
    return PasswordHasher(time_cost=1, memory_cost_kib=8, parallelism=1, max_concurrency=2)


async def test__password_hasher__hash_then_verify(hasher: PasswordHasher) -> None:
    password_hash = await hasher.hash(STRONG_PASSWORD)

    assert password_hash.startswith("$argon2id$")
    assert await hasher.verify(password_hash, STRONG_PASSWORD) is True
    assert await hasher.verify(password_hash, "wrong-password-value") is False


async def test__password_hasher__verify_returns_false_for_malformed_hash(hasher: PasswordHasher) -> None:
    assert await hasher.verify("not-a-hash", STRONG_PASSWORD) is False


async def test__password_hasher__dummy_verify_runs_without_error(hasher: PasswordHasher) -> None:
    await hasher.dummy_verify(STRONG_PASSWORD)


@mark.parametrize("weak", ["short1!", "password1234", "aaaaaaaaaaaa"])
async def test__password_hasher__rejects_weak_passwords(hasher: PasswordHasher, weak: str) -> None:
    with raises(DomainError) as error:
        await hasher.validate_policy(weak)

    assert error.value.code is ErrorCode.WEAK_PASSWORD
    assert weak not in str(error.value.details)


async def test__password_hasher__accepts_strong_password(hasher: PasswordHasher) -> None:
    await hasher.validate_policy(STRONG_PASSWORD)


async def test__password_hasher__rejects_password_derived_from_user_input(hasher: PasswordHasher) -> None:
    with raises(DomainError):
        await hasher.validate_policy("player@example.com", user_inputs=["player@example.com"])
```

**Step 2: Run:** `uv run pytest tests/unit/test_password_hasher.py` — Expected: FAIL `ImportError: PasswordHasher`.

**Step 3: Implement**

```python
# src/core/security.py
from collections.abc import Sequence
from secrets import token_urlsafe

from anyio import CapacityLimiter, to_thread
from argon2 import PasswordHasher as Argon2Hasher
from argon2.exceptions import InvalidHashError, VerificationError
from zxcvbn import zxcvbn

from src.core.errors import DomainError, ErrorCode, ErrorDetailData

_MIN_LENGTH = 12
_MAX_LENGTH = 128
_MIN_ZXCVBN_SCORE = 3


class PasswordHasher:
    """Argon2id with the NFR-005 cost parameters; CPU work runs in worker threads."""

    def __init__(
        self, *, time_cost: int, memory_cost_kib: int, parallelism: int, max_concurrency: int = 4
    ) -> None:
        self._hasher = Argon2Hasher(
            time_cost=time_cost, memory_cost=memory_cost_kib, parallelism=parallelism
        )
        self._limiter = CapacityLimiter(max_concurrency)
        # Verified against when the account does not exist, so the failure path costs the same.
        self._dummy_hash = self._hasher.hash(token_urlsafe(16))

    async def hash(self, password: str) -> str:
        return await to_thread.run_sync(self._hasher.hash, password, limiter=self._limiter)

    async def verify(self, password_hash: str, password: str) -> bool:
        try:
            return await to_thread.run_sync(
                self._hasher.verify, password_hash, password, limiter=self._limiter
            )
        except (VerificationError, InvalidHashError):
            return False

    async def dummy_verify(self, password: str) -> None:
        await self.verify(self._dummy_hash, password)

    async def validate_policy(self, password: str, *, user_inputs: Sequence[str] = ()) -> None:
        if len(password) < _MIN_LENGTH:
            raise _weak("Password must be at least 12 characters.", "too_short")
        result = await to_thread.run_sync(
            lambda: zxcvbn(password, user_inputs=list(user_inputs), max_length=_MAX_LENGTH)
        )
        if result["score"] < _MIN_ZXCVBN_SCORE:
            warning = str(result["feedback"]["warning"]) or "Password is too easy to guess."
            raise _weak(warning, "low_score")


def _weak(message: str, code: str) -> DomainError:
    # Feedback strings come from zxcvbn and never contain the password itself.
    return DomainError(
        ErrorCode.WEAK_PASSWORD,
        "Password does not meet the policy.",
        details=[ErrorDetailData(field="new_password", message=message, code=code)],
    )
```

**Step 4: Run:** `uv run pytest tests/unit/test_password_hasher.py && uv run mypy src tests` — Expected: PASS.

**Step 5: Commit**

```bash
git add src/core/security.py tests/unit/test_password_hasher.py
git commit -m "feat(security): add Argon2id PasswordHasher with zxcvbn policy" -m "Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

---

### Task 9: Access-token codec (JWT, pinned algorithm, `kid`, `fid`)

**Files:**
- Modify: `src/core/security.py` (append, keep private helpers at the bottom)
- Test: `tests/unit/test_access_token_codec.py`

Expiry is checked against the injected `Clock`, not PyJWT's wall clock (`verify_exp` and `verify_iat` are off), so TTL boundary tests work with `FrozenClock`.

**Step 1: Write the failing test**

```python
# tests/unit/test_access_token_codec.py
from datetime import timedelta
from uuid import uuid4

from jwt import encode as jwt_encode
from pytest import fixture, raises

from src.core.errors import DomainError, ErrorCode
from src.core.security import AccessTokenCodec
from src.models.enums import Role
from tests.fakes.clock import FrozenClock

_KEY = "k" * 32


@fixture
def codec(clock: FrozenClock) -> AccessTokenCodec:
    return AccessTokenCodec(signing_key=_KEY, kid="k1", ttl=timedelta(minutes=15), clock=clock)


def test__codec__round_trips_claims(codec: AccessTokenCodec) -> None:
    user_id, trainer_id, family_id = uuid4(), uuid4(), uuid4()

    claims = codec.decode(
        codec.issue(user_id=user_id, role=Role.PLAYER, trainer_id=trainer_id, family_id=family_id)
    )

    assert (claims.user_id, claims.role, claims.trainer_id, claims.family_id, claims.act) == (
        user_id, Role.PLAYER, trainer_id, family_id, None,
    )
    assert claims.jti


def test__codec__super_admin_has_null_trainer(codec: AccessTokenCodec) -> None:
    token = codec.issue(user_id=uuid4(), role=Role.SUPER_ADMIN, trainer_id=None, family_id=uuid4())

    assert codec.decode(token).trainer_id is None


def test__codec__rejects_expired_token_at_boundary(codec: AccessTokenCodec, clock: FrozenClock) -> None:
    token = codec.issue(user_id=uuid4(), role=Role.PLAYER, trainer_id=None, family_id=uuid4())

    clock.advance(timedelta(minutes=15) - timedelta(seconds=1))
    codec.decode(token)
    clock.advance(timedelta(seconds=1))
    with raises(DomainError) as error:
        codec.decode(token)

    assert error.value.code is ErrorCode.UNAUTHENTICATED


def test__codec__rejects_tampered_signature(codec: AccessTokenCodec) -> None:
    token = codec.issue(user_id=uuid4(), role=Role.PLAYER, trainer_id=None, family_id=uuid4())

    with raises(DomainError):
        codec.decode(token[:-2] + ("AA" if not token.endswith("AA") else "BB"))


def test__codec__rejects_alg_none_and_other_algorithms(codec: AccessTokenCodec) -> None:
    payload = {"sub": str(uuid4()), "role": "super_admin", "jti": "j", "fid": str(uuid4()),
               "iat": 1, "exp": 4102444800, "trainer_id": None}

    for token in (
        jwt_encode(payload, None, algorithm="none", headers={"kid": "k1"}),
        jwt_encode(payload, _KEY, algorithm="HS512", headers={"kid": "k1"}),
    ):
        with raises(DomainError):
            codec.decode(token)


def test__codec__rejects_unknown_kid(codec: AccessTokenCodec) -> None:
    payload = {"sub": str(uuid4()), "role": "player", "jti": "j", "fid": str(uuid4()),
               "iat": 1, "exp": 4102444800, "trainer_id": None}

    with raises(DomainError):
        codec.decode(jwt_encode(payload, _KEY, algorithm="HS256", headers={"kid": "other"}))
```

**Step 2: Run:** `uv run pytest tests/unit/test_access_token_codec.py` — Expected: FAIL `ImportError: AccessTokenCodec`.

**Step 3: Implement** (insert above the `_weak` helper so private helpers stay last)

```python
# additions to src/core/security.py
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from jwt import PyJWTError, get_unverified_header
from jwt import decode as jwt_decode
from jwt import encode as jwt_encode

from src.core.ports import Clock
from src.models.enums import Role

_ALGORITHM = "HS256"


@dataclass(frozen=True)
class AccessClaims:
    user_id: UUID
    role: Role
    trainer_id: UUID | None
    family_id: UUID
    jti: str
    expires_at: datetime
    act: UUID | None = None


class AccessTokenCodec:
    """HS256 access tokens. Claims: sub, role, trainer_id, fid, act?, jti, iat, exp (decision A1: `fid`)."""

    def __init__(self, *, signing_key: str, kid: str, ttl: timedelta, clock: Clock) -> None:
        self._key = signing_key
        self._kid = kid
        self._ttl = ttl
        self._clock = clock

    @property
    def expires_in(self) -> int:
        return int(self._ttl.total_seconds())

    def issue(
        self, *, user_id: UUID, role: Role, trainer_id: UUID | None, family_id: UUID,
        act: UUID | None = None,
    ) -> str:
        now = self._clock.now()
        payload: dict[str, str | int | None] = {
            "sub": str(user_id),
            "role": role.value,
            "trainer_id": str(trainer_id) if trainer_id else None,
            "fid": str(family_id),
            "jti": uuid4().hex,
            "iat": int(now.timestamp()),
            "exp": int((now + self._ttl).timestamp()),
        }
        if act is not None:
            payload["act"] = str(act)
        return jwt_encode(payload, self._key, algorithm=_ALGORITHM, headers={"kid": self._kid})

    def decode(self, token: str) -> AccessClaims:
        try:
            header = get_unverified_header(token)
            if header.get("kid") != self._kid or header.get("alg") != _ALGORITHM:
                raise _unauthenticated()
            payload = jwt_decode(
                token, self._key, algorithms=[_ALGORITHM],
                options={"verify_exp": False, "verify_iat": False,
                         "require": ["sub", "exp", "jti", "fid", "role"]},
            )
            claims = AccessClaims(
                user_id=UUID(payload["sub"]),
                role=Role(payload["role"]),
                trainer_id=UUID(payload["trainer_id"]) if payload.get("trainer_id") else None,
                family_id=UUID(payload["fid"]),
                jti=str(payload["jti"]),
                expires_at=datetime.fromtimestamp(int(payload["exp"]), UTC),
                act=UUID(payload["act"]) if payload.get("act") else None,
            )
        except (PyJWTError, KeyError, ValueError, TypeError) as exc:
            raise _unauthenticated() from exc
        if claims.expires_at <= self._clock.now():
            raise _unauthenticated()
        return claims


def _unauthenticated() -> DomainError:
    return DomainError(ErrorCode.UNAUTHENTICATED, "Authentication required.")
```

Note: raising `_unauthenticated()` inside the `try` is caught by none of the listed exceptions (`DomainError` is not among them), so it propagates unchanged.

**Step 4: Run:** `uv run pytest tests/unit/test_access_token_codec.py && uv run mypy src tests` — Expected: PASS.

**Step 5: Commit**

```bash
git add src/core/security.py tests/unit/test_access_token_codec.py
git commit -m "feat(security): add access-token codec with pinned algorithm, kid and clock-based expiry" -m "Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

---

### Task 10: Opaque tokens, HMAC hashing, grace-entry crypto

**Files:**
- Modify: `src/core/security.py`
- Test: `tests/unit/test_opaque_tokens.py`

**Step 1: Write the failing test**

```python
# tests/unit/test_opaque_tokens.py
from src.core.security import (
    decrypt_grace, encrypt_grace, generate_opaque_token, hash_token, hmac_hash, tokens_equal,
)


def test__opaque_token__is_long_unique_and_hashes_to_sha256_hex() -> None:
    first, second = generate_opaque_token(), generate_opaque_token()

    assert first != second
    assert len(first) >= 43
    assert len(hash_token(first)) == 64
    assert hash_token(first) == hash_token(first)


def test__tokens_equal__is_exact_match() -> None:
    assert tokens_equal(hash_token("a"), hash_token("a")) is True
    assert tokens_equal(hash_token("a"), hash_token("b")) is False


def test__hmac_hash__depends_on_salt_and_value() -> None:
    assert hmac_hash("203.0.113.7", "salt-one-123456") != hmac_hash("203.0.113.7", "salt-two-123456")
    assert hmac_hash("a", "salt-one-123456") != hmac_hash("b", "salt-one-123456")
    assert len(hmac_hash("a", "salt-one-123456")) == 64


def test__grace_crypto__round_trips_with_presented_token() -> None:
    presented, successor = generate_opaque_token(), generate_opaque_token()

    assert decrypt_grace(presented, encrypt_grace(presented, successor)) == successor


def test__grace_crypto__wrong_token_or_corrupt_blob_returns_none() -> None:
    blob = encrypt_grace("presented-token", "successor-token")

    assert decrypt_grace("another-token", blob) is None
    assert decrypt_grace("presented-token", blob[:-1] + bytes([blob[-1] ^ 1])) is None
    assert decrypt_grace("presented-token", b"short") is None
```

**Step 2: Run:** `uv run pytest tests/unit/test_opaque_tokens.py` — Expected: FAIL `ImportError`.

**Step 3: Implement** (public functions go above `_weak` and `_unauthenticated`)

```python
# additions to src/core/security.py
from hashlib import sha256
from hmac import compare_digest
from hmac import new as hmac_new
from os import urandom

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

_NONCE_BYTES = 12
_GRACE_INFO = b"refresh-grace-v1"


def generate_opaque_token() -> str:
    return token_urlsafe(32)  # 256 bits


def hash_token(token: str) -> str:
    return sha256(token.encode()).hexdigest()


def tokens_equal(left: str, right: str) -> bool:
    return compare_digest(left.encode(), right.encode())


def hmac_hash(value: str, salt: str) -> str:
    """Salted HMAC-SHA-256 for IP and user-agent values (BR-016)."""
    return hmac_new(salt.encode(), value.encode(), sha256).hexdigest()


def encrypt_grace(presented_token: str, successor_token: str) -> bytes:
    """AES-GCM under a key derived from the consumed token; the DB only stores the token's hash."""
    nonce = urandom(_NONCE_BYTES)
    return nonce + AESGCM(_grace_key(presented_token)).encrypt(nonce, successor_token.encode(), None)


def decrypt_grace(presented_token: str, blob: bytes) -> str | None:
    if len(blob) <= _NONCE_BYTES:
        return None
    try:
        plaintext = AESGCM(_grace_key(presented_token)).decrypt(blob[:_NONCE_BYTES], blob[_NONCE_BYTES:], None)
    except InvalidTag:
        return None
    return plaintext.decode()


def _grace_key(presented_token: str) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=_GRACE_INFO).derive(
        presented_token.encode()
    )
```

**Step 4: Run:** `uv run pytest tests/unit && uv run mypy src tests` — Expected: PASS.

**Step 5: Commit**

```bash
git add src/core/security.py tests/unit/test_opaque_tokens.py
git commit -m "feat(security): add opaque token hashing, HMAC hashing and grace-entry crypto" -m "Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

---

### Task 11: Repositories and test helpers

**Files:**
- Create: `src/repositories/users.py`, `src/repositories/refresh_tokens.py`, `src/repositories/one_time_tokens.py`, `src/repositories/audit.py`, `tests/helpers.py`
- Test: `tests/integration/test_repositories.py`

Repositories never commit and never begin a transaction. Atomic one-time-token consumption compares `expires_at` with the `Clock` value passed in, not with `now()` in SQL.

**Step 1: Write the failing test**

```python
# tests/helpers.py
from collections.abc import Awaitable, Callable
from datetime import datetime
from uuid import UUID, uuid7

from sqlalchemy.ext.asyncio import AsyncSession

from src.core.security import PasswordHasher
from src.models.enums import Role, UserStatus
from src.models.identity import Profile, User
from tests.conftest import STRONG_PASSWORD


async def create_user(
    session: AsyncSession,
    hasher: PasswordHasher,
    *,
    email: str = "player@example.com",
    password: str = STRONG_PASSWORD,
    role: Role = Role.PLAYER,
    status: UserStatus = UserStatus.ACTIVE,
    must_change_password: bool = False,
    email_verified: bool = False,
    username: str | None = None,
) -> User:
    user = User(
        id=uuid7(), email=email, username=username, password_hash=await hasher.hash(password),
        role=role, status=status, must_change_password=must_change_password,
        is_email_verified=email_verified,
    )
    async with session.begin():
        session.add(user)
        session.add(Profile(user_id=user.id, first_name="Test", last_name="User", timezone="UTC"))
    return user


async def read[T](session: AsyncSession, query: Callable[[AsyncSession], Awaitable[T]]) -> T:
    """Run a read inside begin() so autobegin never blocks a later service transaction."""
    async with session.begin():
        return await query(session)


def at(base: datetime, **delta: int) -> datetime:
    from datetime import timedelta

    return base + timedelta(**delta)
```

(Move the `timedelta` import to the module header when you write it; it is shown inline only to keep the snippet short. `UUID` import is not needed.)

```python
# tests/integration/test_repositories.py
from datetime import timedelta

from pytest import fixture, mark
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.security import PasswordHasher
from src.models.enums import OneTimeTokenPurpose, Role
from src.models.identity import OneTimeToken, RefreshToken
from src.repositories.one_time_tokens import OneTimeTokenRepository
from src.repositories.refresh_tokens import RefreshTokenRepository
from src.repositories.users import UserRepository
from tests.conftest import START
from tests.helpers import create_user, read
from uuid import uuid4, uuid7

pytestmark = mark.integration


@fixture
def hasher() -> PasswordHasher:
    return PasswordHasher(time_cost=1, memory_cost_kib=8, parallelism=1)


async def test__user_repository__finds_by_email_case_insensitively_and_by_username(
    db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    user = await create_user(db_session, hasher, email="Kid@Example.com", username="kid_1")
    repo = UserRepository(db_session)

    by_email = await read(db_session, lambda s: repo.find_by_login("kid@example.COM"))
    by_username = await read(db_session, lambda s: repo.find_by_login("KID_1"))
    missing = await read(db_session, lambda s: repo.find_by_login("nobody@example.com"))

    assert by_email is not None and by_email.id == user.id
    assert by_username is not None and by_username.id == user.id
    assert missing is None


async def test__one_time_token__is_single_use_and_purpose_bound(
    db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    user = await create_user(db_session, hasher)
    repo = OneTimeTokenRepository(db_session)
    async with db_session.begin():
        repo.add(OneTimeToken(
            id=uuid7(), user_id=user.id, purpose=OneTimeTokenPurpose.PASSWORD_RESET,
            token_hash="h1", expires_at=START + timedelta(hours=1),
        ))

    async with db_session.begin():
        wrong_purpose = await repo.consume("h1", OneTimeTokenPurpose.EMAIL_VERIFY, START)
        first = await repo.consume("h1", OneTimeTokenPurpose.PASSWORD_RESET, START)
        second = await repo.consume("h1", OneTimeTokenPurpose.PASSWORD_RESET, START)

    assert wrong_purpose is None
    assert first is not None and first.used_at == START
    assert second is None


async def test__one_time_token__expired_token_is_not_consumable(
    db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    user = await create_user(db_session, hasher)
    repo = OneTimeTokenRepository(db_session)
    async with db_session.begin():
        repo.add(OneTimeToken(
            id=uuid7(), user_id=user.id, purpose=OneTimeTokenPurpose.EMAIL_VERIFY,
            token_hash="h2", expires_at=START + timedelta(hours=24),
        ))

    async with db_session.begin():
        expired = await repo.consume("h2", OneTimeTokenPurpose.EMAIL_VERIFY, START + timedelta(hours=24))

    assert expired is None


async def test__one_time_token__supersede_open_marks_previous_as_used(
    db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    user = await create_user(db_session, hasher)
    repo = OneTimeTokenRepository(db_session)
    async with db_session.begin():
        repo.add(OneTimeToken(
            id=uuid7(), user_id=user.id, purpose=OneTimeTokenPurpose.PASSWORD_RESET,
            token_hash="old", expires_at=START + timedelta(hours=1),
        ))

    async with db_session.begin():
        await repo.supersede_open(user.id, OneTimeTokenPurpose.PASSWORD_RESET, START)
        consumed = await repo.consume("old", OneTimeTokenPurpose.PASSWORD_RESET, START)

    assert consumed is None


async def test__refresh_repository__revokes_family_and_other_families(
    db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    user = await create_user(db_session, hasher, role=Role.PLAYER)
    repo = RefreshTokenRepository(db_session)
    keep_family, other_family = uuid4(), uuid4()
    async with db_session.begin():
        for index, family in enumerate((keep_family, other_family, other_family)):
            repo.add(RefreshToken(
                id=uuid7(), user_id=user.id, family_id=family, trainer_id=None,
                token_hash=f"h{index}", expires_at=START + timedelta(days=30),
            ))

    async with db_session.begin():
        await repo.revoke_user_families(user.id, START, except_family_id=keep_family)
    revoked = {row.token_hash: row.revoked_at for row in await read(db_session, lambda s: repo.list_for_user(user.id))}

    assert revoked == {"h0": None, "h1": START, "h2": START}
```

**Step 2: Run:** `uv run pytest tests/integration/test_repositories.py` — Expected: FAIL `ModuleNotFoundError: src.repositories.users`.

**Step 3: Implement**

```python
# src/repositories/users.py
from uuid import UUID

from sqlalchemy import case, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.identity import Profile, User


class UserRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    def add(self, user: User, profile: Profile) -> None:
        self._session.add_all([user, profile])

    async def get_by_id(self, user_id: UUID) -> User | None:
        return await self._session.get(User, user_id)

    async def get_for_update(self, user_id: UUID) -> User | None:
        result = await self._session.execute(
            select(User).where(User.id == user_id).with_for_update().execution_options(populate_existing=True)
        )
        return result.scalar_one_or_none()

    async def find_by_email(self, email: str) -> User | None:
        result = await self._session.execute(select(User).where(User.email == email))
        return result.scalar_one_or_none()

    async def find_by_login(self, identifier: str) -> User | None:
        """Email or username (D-07). An email match wins if both exist."""
        result = await self._session.execute(
            select(User)
            .where(or_(User.email == identifier, User.username == identifier))
            .order_by(case((User.email == identifier, 0), else_=1))
            .limit(1)
        )
        return result.scalar_one_or_none()

    async def get_profile(self, user_id: UUID) -> Profile | None:
        return await self._session.get(Profile, user_id)
```

```python
# src/repositories/refresh_tokens.py
from datetime import datetime
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.identity import RefreshToken


class RefreshTokenRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    def add(self, token: RefreshToken) -> None:
        self._session.add(token)

    async def flush(self) -> None:
        await self._session.flush()

    async def get_by_id(self, token_id: UUID) -> RefreshToken | None:
        return await self._session.get(RefreshToken, token_id)

    async def get_by_hash(self, token_hash: str) -> RefreshToken | None:
        result = await self._session.execute(select(RefreshToken).where(RefreshToken.token_hash == token_hash))
        return result.scalar_one_or_none()

    async def get_by_hash_for_update(self, token_hash: str) -> RefreshToken | None:
        result = await self._session.execute(
            select(RefreshToken).where(RefreshToken.token_hash == token_hash)
            .with_for_update().execution_options(populate_existing=True)
        )
        return result.scalar_one_or_none()

    async def list_for_user(self, user_id: UUID) -> list[RefreshToken]:
        result = await self._session.execute(
            select(RefreshToken).where(RefreshToken.user_id == user_id)
            .order_by(RefreshToken.token_hash).execution_options(populate_existing=True)
        )
        return list(result.scalars())

    async def revoke_family(self, family_id: UUID, now: datetime) -> None:
        await self._session.execute(
            update(RefreshToken)
            .where(RefreshToken.family_id == family_id, RefreshToken.revoked_at.is_(None))
            .values(revoked_at=now)
            .execution_options(synchronize_session=False)
        )

    async def revoke_user_families(
        self, user_id: UUID, now: datetime, *, except_family_id: UUID | None = None
    ) -> None:
        statement = (
            update(RefreshToken)
            .where(RefreshToken.user_id == user_id, RefreshToken.revoked_at.is_(None))
            .values(revoked_at=now)
            .execution_options(synchronize_session=False)
        )
        if except_family_id is not None:
            statement = statement.where(RefreshToken.family_id != except_family_id)
        await self._session.execute(statement)
```

```python
# src/repositories/one_time_tokens.py
from datetime import datetime
from uuid import UUID

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.enums import OneTimeTokenPurpose
from src.models.identity import OneTimeToken


class OneTimeTokenRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    def add(self, token: OneTimeToken) -> None:
        self._session.add(token)

    async def supersede_open(self, user_id: UUID, purpose: OneTimeTokenPurpose, now: datetime) -> None:
        """Only the latest link works (architect section 2)."""
        await self._session.execute(
            update(OneTimeToken)
            .where(
                OneTimeToken.user_id == user_id,
                OneTimeToken.purpose == purpose,
                OneTimeToken.used_at.is_(None),
            )
            .values(used_at=now)
            .execution_options(synchronize_session=False)
        )

    async def consume(
        self, token_hash: str, purpose: OneTimeTokenPurpose, now: datetime
    ) -> OneTimeToken | None:
        """Atomic conditional UPDATE ... RETURNING; wrong, used and expired tokens all return None."""
        result = await self._session.execute(
            update(OneTimeToken)
            .where(
                OneTimeToken.token_hash == token_hash,
                OneTimeToken.purpose == purpose,
                OneTimeToken.used_at.is_(None),
                OneTimeToken.expires_at > now,
            )
            .values(used_at=now)
            .returning(OneTimeToken)
            .execution_options(populate_existing=True)
        )
        return result.scalar_one_or_none()

    async def get_by_id(self, token_id: UUID) -> OneTimeToken | None:
        return await self._session.get(OneTimeToken, token_id)
```

```python
# src/repositories/audit.py
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.audit import AuditLog


class AuditRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    def add(self, entry: AuditLog) -> None:
        self._session.add(entry)
```

**Step 4: Run:** `uv run pytest tests/integration/test_repositories.py && uv run mypy src tests` — Expected: PASS.

**Step 5: Commit**

```bash
git add src/repositories tests
git commit -m "feat(repositories): add user, refresh-token, one-time-token and audit repositories" -m "Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

---

### Task 12: AuditService and TenantContextService

**Files:**
- Create: `src/services/audit.py`, `src/services/tenancy.py`
- Test: `tests/integration/test_audit_service.py`, `tests/unit/test_tenancy.py`

**Step 1: Write the failing tests**

```python
# tests/unit/test_tenancy.py
from uuid import uuid4

from pytest import mark

from src.models.enums import Role
from src.models.identity import User
from src.services.tenancy import TenantContextService


def _user(role: Role) -> User:
    return User(id=uuid4(), email="u@example.com", password_hash="x", role=role)


async def test__tenancy__default_context_per_role() -> None:
    service = TenantContextService()
    trainer = _user(Role.TRAINER)

    assert await service.default_trainer_id(trainer) == trainer.id
    assert await service.default_trainer_id(_user(Role.SUPER_ADMIN)) is None
    assert await service.default_trainer_id(_user(Role.PLAYER)) is None  # links arrive in P2


@mark.parametrize(
    ("role", "own_id", "expected"),
    [(Role.TRAINER, True, True), (Role.TRAINER, False, False), (Role.SUPER_ADMIN, False, False)],
)
async def test__tenancy__trainer_valid_only_for_own_id(role: Role, own_id: bool, expected: bool) -> None:
    service = TenantContextService()
    user = _user(role)

    assert await service.is_valid(user, user.id if own_id else uuid4()) is expected


async def test__tenancy__no_tenant_is_valid_for_admin_player_coach() -> None:
    service = TenantContextService()

    assert [await service.is_valid(_user(role), None) for role in (Role.SUPER_ADMIN, Role.PLAYER, Role.COACH)] == [True] * 3
    assert await service.is_valid(_user(Role.TRAINER), None) is False
```

```python
# tests/integration/test_audit_service.py
from uuid import uuid4

from pytest import mark
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.context import RequestContext
from src.models.audit import AuditLog
from src.repositories.audit import AuditRepository
from src.services.audit import AuditService
from tests.fakes.clock import FrozenClock
from tests.helpers import read

pytestmark = mark.integration


async def test__audit_service__records_entry_with_clock_time_and_context(
    db_session: AsyncSession, clock: FrozenClock
) -> None:
    actor, target = uuid4(), uuid4()
    service = AuditService(AuditRepository(db_session), clock)
    ctx = RequestContext(ip="203.0.113.7", ip_hash="iphash", ua_hash=None, request_id="req-12345678")

    async with db_session.begin():
        service.record(
            "refresh.reuse_detected", actor_user_id=actor, target_type="refresh_family",
            target_id=target, metadata={"family": "x"}, ctx=ctx,
        )
    rows = await read(db_session, lambda s: s.scalars(select(AuditLog)))

    entry = rows.one()
    assert (entry.action, entry.actor_user_id, entry.target_id, entry.metadata_, entry.request_id, entry.ip_hash) == (
        "refresh.reuse_detected", actor, target, {"family": "x"}, "req-12345678", "iphash",
    )
    assert entry.occurred_at == clock.now()
```

**Step 2: Run:** `uv run pytest tests/unit/test_tenancy.py tests/integration/test_audit_service.py` — Expected: FAIL `ModuleNotFoundError`.

**Step 3: Implement**

```python
# src/services/audit.py
from collections.abc import Mapping
from uuid import UUID, uuid7

from src.core.context import RequestContext
from src.core.ports import Clock
from src.models.audit import AuditLog
from src.repositories.audit import AuditRepository


class AuditService:
    """Append-only. `metadata` may hold ids, codes and field names only, never PII."""

    def __init__(self, repository: AuditRepository, clock: Clock) -> None:
        self._repository = repository
        self._clock = clock

    def record(
        self,
        action: str,
        *,
        actor_user_id: UUID | None,
        target_type: str,
        target_id: UUID | None,
        metadata: Mapping[str, str] | None = None,
        act_user_id: UUID | None = None,
        ctx: RequestContext | None = None,
    ) -> None:
        self._repository.add(AuditLog(
            id=uuid7(), actor_user_id=actor_user_id, act_user_id=act_user_id, action=action,
            target_type=target_type, target_id=target_id,
            metadata_=dict(metadata) if metadata else None,
            request_id=ctx.request_id if ctx else None, ip_hash=ctx.ip_hash if ctx else None,
            occurred_at=self._clock.now(),
        ))
```

```python
# src/services/tenancy.py
from uuid import UUID

from src.models.enums import Role
from src.models.identity import User


class TenantContextService:
    """Seam for tenant-link rules (decision A5). P1 knows trainers and super_admins only.

    P2 replaces the player/coach branches with trainer_player_links / coach_profiles lookups
    and a `most recently linked active trainer` default context; nothing else changes.
    """

    async def default_trainer_id(self, user: User) -> UUID | None:
        return user.id if user.role is Role.TRAINER else None

    async def is_valid(self, user: User, trainer_id: UUID | None) -> bool:
        if user.role is Role.TRAINER:
            return trainer_id == user.id
        return trainer_id is None
```

**Step 4: Run:** `uv run pytest tests/unit/test_tenancy.py tests/integration/test_audit_service.py` — Expected: PASS.

**Step 5: Commit**

```bash
git add src/services tests
git commit -m "feat(services): add AuditService and TenantContextService seam" -m "Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

---

### Task 13: SessionService (issue pairs, rotate with grace)

**Files:**
- Create: `src/services/sessions.py`
- Test: `tests/integration/test_sessions.py`

This is the security-critical piece (FR-002, BR-004, D-09 as amended in architect section 5). `SessionService` is **transaction-agnostic**: it never calls `begin()`; the entrypoint service (`AuthService`) owns the transaction. The reuse branch writes its revocation and audit row, then returns `RotationReuse`; the caller must commit that work and only then raise (raising inside `begin()` would roll the revocation back).

**Step 1: Write the failing tests**

```python
# tests/integration/test_sessions.py
from datetime import timedelta

from pytest import fixture, mark
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.context import RequestContext
from src.core.security import AccessTokenCodec, PasswordHasher, hash_token
from src.models.identity import User
from src.repositories.audit import AuditRepository
from src.repositories.refresh_tokens import RefreshTokenRepository
from src.services.audit import AuditService
from src.services.sessions import (
    IssuedTokens, Replayed, RotationInvalid, RotationReuse, Rotated, SessionService,
)
from tests.fakes.clock import FrozenClock
from tests.helpers import create_user, read

pytestmark = mark.integration

_CTX = RequestContext(ip="203.0.113.7", ip_hash="iph", ua_hash="uah", request_id="req-12345678")
_GRACE = timedelta(seconds=5)


@fixture
def hasher() -> PasswordHasher:
    return PasswordHasher(time_cost=1, memory_cost_kib=8, parallelism=1)


@fixture
def codec(clock: FrozenClock) -> AccessTokenCodec:
    return AccessTokenCodec(signing_key="k" * 32, kid="k1", ttl=timedelta(minutes=15), clock=clock)


@fixture
def sessions(db_session: AsyncSession, clock: FrozenClock, codec: AccessTokenCodec) -> SessionService:
    tokens = RefreshTokenRepository(db_session)
    return SessionService(
        tokens=tokens, audit=AuditService(AuditRepository(db_session), clock), codec=codec,
        clock=clock, refresh_ttl=timedelta(days=30), grace=_GRACE,
    )


async def _issue(db_session: AsyncSession, sessions: SessionService, hasher: PasswordHasher) -> tuple[User, IssuedTokens]:
    user = await create_user(db_session, hasher)
    async with db_session.begin():
        issued = await sessions.issue_pair(user, trainer_id=None, ctx=_CTX)
    return user, issued


async def _allow(_: object) -> bool:
    return True


async def _deny(_: object) -> bool:
    return False


async def test__sessions__rotation_consumes_token_and_issues_successor_in_same_family(
    db_session: AsyncSession, sessions: SessionService, hasher: PasswordHasher, codec: AccessTokenCodec
) -> None:
    user, issued = await _issue(db_session, sessions, hasher)

    async with db_session.begin():
        outcome = await sessions.rotate(issued.refresh_token, ctx=_CTX, guard=_allow)

    assert isinstance(outcome, Rotated)
    assert outcome.refresh_token != issued.refresh_token
    assert codec.decode(issued.access_token).family_id == outcome.family_id
    old = await read(db_session, lambda s: RefreshTokenRepository(s).get_by_hash(hash_token(issued.refresh_token)))
    assert old is not None and old.consumed_at is not None and old.grace_ciphertext is not None


async def test__sessions__retry_inside_grace_returns_same_successor(
    db_session: AsyncSession, sessions: SessionService, hasher: PasswordHasher, clock: FrozenClock
) -> None:
    _, issued = await _issue(db_session, sessions, hasher)
    async with db_session.begin():
        first = await sessions.rotate(issued.refresh_token, ctx=_CTX, guard=_allow)
    clock.advance(_GRACE)  # boundary: exactly 5 s is still inside the window

    async with db_session.begin():
        retry = await sessions.rotate(issued.refresh_token, ctx=_CTX, guard=_allow)

    assert isinstance(first, Rotated) and isinstance(retry, Replayed)
    assert retry.refresh_token == first.refresh_token


async def test__sessions__reuse_after_grace_revokes_family_and_audits(
    db_session: AsyncSession, sessions: SessionService, hasher: PasswordHasher, clock: FrozenClock
) -> None:
    user, issued = await _issue(db_session, sessions, hasher)
    async with db_session.begin():
        first = await sessions.rotate(issued.refresh_token, ctx=_CTX, guard=_allow)
    assert isinstance(first, Rotated)
    clock.advance(_GRACE + timedelta(seconds=1))

    async with db_session.begin():
        reuse = await sessions.rotate(issued.refresh_token, ctx=_CTX, guard=_allow)
    async with db_session.begin():
        after = await sessions.rotate(first.refresh_token, ctx=_CTX, guard=_allow)

    assert isinstance(reuse, RotationReuse) and reuse.user_id == user.id
    assert isinstance(after, RotationInvalid)  # successor was revoked with the family


async def test__sessions__replay_is_refused_once_successor_was_consumed(
    db_session: AsyncSession, sessions: SessionService, hasher: PasswordHasher
) -> None:
    _, issued = await _issue(db_session, sessions, hasher)
    async with db_session.begin():
        first = await sessions.rotate(issued.refresh_token, ctx=_CTX, guard=_allow)
    assert isinstance(first, Rotated)
    async with db_session.begin():
        await sessions.rotate(first.refresh_token, ctx=_CTX, guard=_allow)  # successor used

    async with db_session.begin():
        replay = await sessions.rotate(issued.refresh_token, ctx=_CTX, guard=_allow)

    assert isinstance(replay, RotationReuse)


async def test__sessions__unknown_expired_and_guarded_tokens_are_invalid(
    db_session: AsyncSession, sessions: SessionService, hasher: PasswordHasher, clock: FrozenClock
) -> None:
    _, issued = await _issue(db_session, sessions, hasher)

    async with db_session.begin():
        unknown = await sessions.rotate("x" * 43, ctx=_CTX, guard=_allow)
        guarded = await sessions.rotate(issued.refresh_token, ctx=_CTX, guard=_deny)
    clock.advance(timedelta(days=30))
    async with db_session.begin():
        expired = await sessions.rotate(issued.refresh_token, ctx=_CTX, guard=_allow)

    assert [type(unknown), type(guarded), type(expired)] == [RotationInvalid] * 3
    row = await read(db_session, lambda s: RefreshTokenRepository(s).get_by_hash(hash_token(issued.refresh_token)))
    assert row is not None and row.consumed_at is None  # a denied guard must not consume the token
```

**Step 2: Run:** `uv run pytest tests/integration/test_sessions.py` — Expected: FAIL `ModuleNotFoundError: src.services.sessions`.

**Step 3: Implement**

```python
# src/services/sessions.py
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID, uuid4, uuid7

from src.core.context import RequestContext
from src.core.ports import Clock
from src.core.security import (
    AccessTokenCodec, decrypt_grace, encrypt_grace, generate_opaque_token, hash_token,
)
from src.models.identity import RefreshToken, User
from src.repositories.refresh_tokens import RefreshTokenRepository
from src.services.audit import AuditService

RefreshGuard = Callable[[RefreshToken], Awaitable[bool]]


@dataclass(frozen=True)
class IssuedTokens:
    access_token: str
    refresh_token: str
    expires_in: int
    trainer_id: UUID | None


@dataclass(frozen=True)
class Rotated:
    user_id: UUID
    family_id: UUID
    trainer_id: UUID | None
    refresh_token: str


@dataclass(frozen=True)
class Replayed:
    user_id: UUID
    family_id: UUID
    trainer_id: UUID | None
    refresh_token: str


@dataclass(frozen=True)
class RotationInvalid:
    pass


@dataclass(frozen=True)
class RotationReuse:
    user_id: UUID


RotationOutcome = Rotated | Replayed | RotationInvalid | RotationReuse


class SessionService:
    """Refresh-token lifecycle. Never opens a transaction; the caller owns it."""

    def __init__(
        self, *, tokens: RefreshTokenRepository, audit: AuditService, codec: AccessTokenCodec,
        clock: Clock, refresh_ttl: timedelta, grace: timedelta,
    ) -> None:
        self._tokens = tokens
        self._audit = audit
        self._codec = codec
        self._clock = clock
        self._refresh_ttl = refresh_ttl
        self._grace = grace

    async def issue_pair(
        self, user: User, *, trainer_id: UUID | None, ctx: RequestContext,
        family_id: UUID | None = None,
    ) -> IssuedTokens:
        family = family_id or uuid4()
        plaintext = self._new_refresh_row(user.id, family, trainer_id, ctx)
        await self._tokens.flush()
        return self.access_for(user, family_id=family, trainer_id=trainer_id, refresh_token=plaintext)

    def access_for(
        self, user: User, *, family_id: UUID, trainer_id: UUID | None, refresh_token: str
    ) -> IssuedTokens:
        access = self._codec.issue(
            user_id=user.id, role=user.role, trainer_id=trainer_id, family_id=family_id
        )
        return IssuedTokens(access, refresh_token, self._codec.expires_in, trainer_id)

    async def rotate(
        self, presented: str, *, ctx: RequestContext, guard: RefreshGuard
    ) -> RotationOutcome:
        now = self._clock.now()
        row = await self._tokens.get_by_hash_for_update(hash_token(presented))
        if row is None or row.revoked_at is not None or row.expires_at <= now:
            return RotationInvalid()
        if row.consumed_at is not None:
            return await self._handle_consumed(row, presented, now, ctx, guard)
        if not await guard(row):
            return RotationInvalid()
        successor_plaintext = self._new_refresh_row(row.user_id, row.family_id, row.trainer_id, ctx)
        await self._tokens.flush()
        successor = await self._tokens.get_by_hash(hash_token(successor_plaintext))
        row.consumed_at = now
        row.successor_id = successor.id if successor else None
        row.grace_ciphertext = encrypt_grace(presented, successor_plaintext)
        return Rotated(row.user_id, row.family_id, row.trainer_id, successor_plaintext)

    async def revoke_family(self, family_id: UUID) -> None:
        await self._tokens.revoke_family(family_id, self._clock.now())

    async def _handle_consumed(
        self, row: RefreshToken, presented: str, now: datetime, ctx: RequestContext, guard: RefreshGuard
    ) -> RotationOutcome:
        replay = await self._try_replay(row, presented, now)
        if replay is not None and await guard(row):
            return replay
        await self._tokens.revoke_family(row.family_id, now)
        self._audit.record(
            "refresh.reuse_detected", actor_user_id=row.user_id, target_type="refresh_family",
            target_id=row.family_id, ctx=ctx,
        )
        return RotationReuse(row.user_id)

    async def _try_replay(self, row: RefreshToken, presented: str, now: datetime) -> Replayed | None:
        if (
            row.consumed_at is None
            or now - row.consumed_at > self._grace
            or row.grace_ciphertext is None
            or row.successor_id is None
        ):
            return None
        successor = await self._tokens.get_by_id(row.successor_id)
        plaintext = decrypt_grace(presented, row.grace_ciphertext)
        if (
            successor is None or plaintext is None or successor.consumed_at is not None
            or successor.revoked_at is not None or successor.expires_at <= now
        ):
            return None
        return Replayed(row.user_id, row.family_id, row.trainer_id, plaintext)

    def _new_refresh_row(
        self, user_id: UUID, family_id: UUID, trainer_id: UUID | None, ctx: RequestContext
    ) -> str:
        plaintext = generate_opaque_token()
        self._tokens.add(RefreshToken(
            id=uuid7(), user_id=user_id, family_id=family_id, trainer_id=trainer_id,
            token_hash=hash_token(plaintext), expires_at=self._clock.now() + self._refresh_ttl,
            ip_hash=ctx.ip_hash, ua_hash=ctx.ua_hash,
        ))
        return plaintext
```

Grace window boundary: `now - consumed_at > grace` is "outside", so exactly 5 s is inside. The same-row `row.consumed_at` is a bulk-loaded value (`populate_existing`), so it reflects the committed state.

**Step 4: Run:** `uv run pytest tests/integration/test_sessions.py && uv run mypy src tests` — Expected: PASS.

**Step 5: Commit**

```bash
git add src/services/sessions.py tests/integration/test_sessions.py
git commit -m "feat(services): add SessionService with refresh rotation, grace replay and reuse detection" -m "Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

---

### Task 14: RateLimiter (Redis fixed window)

**Files:**
- Create: `src/core/rate_limit.py`
- Test: `tests/unit/test_rate_limiter.py`

**Step 1: Write the failing test**

```python
# tests/unit/test_rate_limiter.py
from datetime import timedelta

from fakeredis import FakeAsyncRedis
from pytest import fixture, raises

from src.core.errors import DomainError, ErrorCode
from src.core.rate_limit import LOGIN_PER_IDENTIFIER, RateLimiter, RateRule
from tests.fakes.clock import FrozenClock

_RULE = RateRule(name="test", limit=3, window_seconds=60)


@fixture
async def redis() -> FakeAsyncRedis:
    return FakeAsyncRedis()


async def test__rate_limiter__allows_up_to_limit_then_raises_with_retry_after(
    redis: FakeAsyncRedis, clock: FrozenClock
) -> None:
    limiter = RateLimiter(redis, clock)
    for _ in range(3):
        await limiter.hit(_RULE, "subject")

    with raises(DomainError) as error:
        await limiter.hit(_RULE, "subject")

    assert error.value.code is ErrorCode.RATE_LIMITED
    assert 1 <= int(error.value.headers["Retry-After"]) <= 60


async def test__rate_limiter__window_rolls_over(redis: FakeAsyncRedis, clock: FrozenClock) -> None:
    limiter = RateLimiter(redis, clock)
    for _ in range(3):
        await limiter.hit(_RULE, "subject")

    clock.advance(timedelta(seconds=60))

    await limiter.hit(_RULE, "subject")


async def test__rate_limiter__subjects_are_independent_and_not_stored_in_clear(
    redis: FakeAsyncRedis, clock: FrozenClock
) -> None:
    limiter = RateLimiter(redis, clock)
    for _ in range(3):
        await limiter.hit(_RULE, "player@example.com")

    await limiter.hit(_RULE, "other@example.com")

    assert all(b"example.com" not in key for key in await redis.keys("*"))


def test__rate_rules__match_the_contract() -> None:
    assert (LOGIN_PER_IDENTIFIER.limit, LOGIN_PER_IDENTIFIER.window_seconds) == (5, 60)
```

**Step 2: Run:** `uv run pytest tests/unit/test_rate_limiter.py` — Expected: FAIL `ModuleNotFoundError`.

**Step 3: Implement**

```python
# src/core/rate_limit.py
from dataclasses import dataclass
from hashlib import sha256

from redis.asyncio import Redis

from src.core.errors import DomainError, ErrorCode
from src.core.ports import Clock


@dataclass(frozen=True)
class RateRule:
    name: str
    limit: int
    window_seconds: int


LOGIN_PER_IP = RateRule("login_ip", 10, 60)
LOGIN_PER_IDENTIFIER = RateRule("login_identifier", 5, 60)
LOGIN_PER_USER = RateRule("login_user", 5, 60)
PASSWORD_RESET_PER_EMAIL = RateRule("reset_email", 5, 3600)
VERIFY_RESEND_PER_USER = RateRule("verify_resend_user", 3, 3600)
DEFAULT_PER_PRINCIPAL = RateRule("default_principal", 300, 60)
DEFAULT_PER_IP = RateRule("default_ip", 300, 60)  # decision A3


class RateLimiter:
    """Fixed window on Redis; the subject is hashed so emails never appear in key names."""

    def __init__(self, redis: Redis, clock: Clock) -> None:
        self._redis = redis
        self._clock = clock

    async def hit(self, rule: RateRule, subject: str) -> None:
        now = int(self._clock.now().timestamp())
        window = now // rule.window_seconds
        key = f"rl:{rule.name}:{sha256(subject.lower().encode()).hexdigest()[:32]}:{window}"
        async with self._redis.pipeline(transaction=True) as pipeline:
            pipeline.incr(key)
            pipeline.expire(key, rule.window_seconds + 1, nx=True)
            count, _ = await pipeline.execute()
        if count > rule.limit:
            retry_after = max(1, (window + 1) * rule.window_seconds - now)
            raise DomainError(
                ErrorCode.RATE_LIMITED, "Too many requests.", headers={"Retry-After": str(retry_after)}
            )
```

**Step 4: Run:** `uv run pytest tests/unit/test_rate_limiter.py && uv run mypy src tests` — Expected: PASS.

**Step 5: Commit**

```bash
git add src/core/rate_limit.py tests/unit/test_rate_limiter.py
git commit -m "feat(core): add Redis fixed-window RateLimiter with contract rules" -m "Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

---

### Task 15: PrincipalCache, AppState and `deps.py`

**Files:**
- Create: `src/services/principal_cache.py`, `src/api/state.py`, `src/api/deps.py`
- Test: `tests/unit/test_principal_cache.py`, `tests/e2e/conftest.py`, `tests/e2e/test_principal_deps.py`

`deps.py` is the contract Epics 02-08 rely on (`current_principal`, `require_role`, `require_tenant_scope`, `SuperAdminScope`). The forced-password-change gate is applied by **dependency choice**, not a path allowlist: the three exempt routes (`GET /me`, `POST /me/password`, `POST /auth/logout`) depend on `get_principal`; everything else depends on `get_gated_principal` (directly, or through `require_role` / `require_tenant_scope`).

**Step 1: Write the failing tests**

```python
# tests/unit/test_principal_cache.py
from uuid import uuid4

from fakeredis import FakeAsyncRedis

from src.models.enums import Role, UserStatus
from src.services.principal_cache import PrincipalCache, PrincipalState

_STATE = PrincipalState(Role.PLAYER, UserStatus.ACTIVE, False, True, True)


async def test__principal_cache__round_trips_and_expires() -> None:
    redis = FakeAsyncRedis()
    cache = PrincipalCache(redis, ttl_seconds=30)
    user_id, trainer_id = uuid4(), uuid4()

    assert await cache.get(user_id, trainer_id) is None
    await cache.set(user_id, trainer_id, _STATE)

    assert await cache.get(user_id, trainer_id) == _STATE
    assert 0 < await redis.ttl(f"principal:{user_id}") <= 30


async def test__principal_cache__invalidate_drops_every_tenant_context() -> None:
    cache = PrincipalCache(FakeAsyncRedis(), ttl_seconds=30)
    user_id = uuid4()
    await cache.set(user_id, None, _STATE)
    await cache.set(user_id, uuid4(), _STATE)

    await cache.invalidate(user_id)

    assert await cache.get(user_id, None) is None
```

```python
# tests/e2e/conftest.py
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import timedelta

from fakeredis import FakeAsyncRedis
from httpx import ASGITransport, AsyncClient
from pytest import fixture
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.state import AppState
from src.core.config import Settings
from src.core.ports import JobQueue
from src.core.security import AccessTokenCodec, PasswordHasher
from src.main import create_app
from tests.fakes.clock import FrozenClock
from tests.fakes.queue import InMemoryJobQueue


@fixture
def hasher(settings: Settings) -> PasswordHasher:
    return PasswordHasher(
        time_cost=settings.argon2_time_cost, memory_cost_kib=settings.argon2_memory_cost_kib,
        parallelism=settings.argon2_parallelism,
    )


@fixture
def codec(settings: Settings, clock: FrozenClock) -> AccessTokenCodec:
    return AccessTokenCodec(
        signing_key=settings.jwt_signing_key.get_secret_value(), kid=settings.jwt_kid,
        ttl=settings.access_ttl, clock=clock,
    )


@fixture
async def redis() -> AsyncIterator[FakeAsyncRedis]:
    client = FakeAsyncRedis()
    yield client
    await client.aclose()


@fixture
def job_queue() -> InMemoryJobQueue:
    return InMemoryJobQueue()


@fixture
def app_state(
    settings: Settings, clock: FrozenClock, hasher: PasswordHasher, codec: AccessTokenCodec,
    redis: FakeAsyncRedis, job_queue: InMemoryJobQueue, db_session: AsyncSession,
) -> AppState:
    @asynccontextmanager
    async def _borrow_test_session() -> AsyncIterator[AsyncSession]:
        yield db_session  # the savepoint-bound session; never closed here

    def _queue() -> JobQueue:
        return job_queue

    return AppState(
        settings=settings, session_factory=_borrow_test_session, redis=redis, clock=clock,
        hasher=hasher, codec=codec, job_queue_factory=_queue,
    )


@fixture
async def client(app_state: AppState) -> AsyncIterator[AsyncClient]:
    app = create_app(app_state)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        yield http


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def session_factory_type() -> type[AbstractAsyncContextManager[AsyncSession]]:  # pragma: no cover
    raise NotImplementedError
```

(Delete the last helper; it only documents the `SessionFactory` alias and is not used.)

```python
# tests/e2e/test_principal_deps.py
from datetime import timedelta
from http import HTTPStatus
from typing import Annotated
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, FastAPI
from httpx import ASGITransport, AsyncClient
from pytest import fixture, mark
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.deps import (
    Principal, SuperAdminScope, TenantScope, get_gated_principal, get_principal, require_role,
    require_super_admin_scope, require_tenant_scope,
)
from src.api.state import AppState
from src.core.security import AccessTokenCodec, PasswordHasher
from src.main import create_app
from src.models.enums import Role, UserStatus
from tests.e2e.conftest import bearer
from tests.fakes.clock import FrozenClock
from tests.helpers import create_user

pytestmark = mark.integration


@fixture
async def probe(app_state: AppState) -> AsyncClient:
    """Minimal app with probe routes on top of the production error handlers."""
    app: FastAPI = create_app(app_state)
    router = APIRouter()

    @router.get("/probe/exempt")
    async def exempt(principal: Annotated[Principal, Depends(get_principal)]) -> dict[str, str]:
        return {"user": str(principal.user_id)}

    @router.get("/probe/gated")
    async def gated(principal: Annotated[Principal, Depends(get_gated_principal)]) -> dict[str, str]:
        return {"role": principal.role.value}

    @router.get("/probe/trainer-only")
    async def trainer_only(principal: Annotated[Principal, Depends(require_role(Role.TRAINER))]) -> dict[str, str]:
        return {"role": principal.role.value}

    @router.get("/probe/tenant")
    async def tenant(scope: Annotated[TenantScope, Depends(require_tenant_scope)]) -> dict[str, str]:
        return {"trainer_id": str(scope.trainer_id)}

    @router.get("/probe/admin")
    async def admin(_: Annotated[SuperAdminScope, Depends(require_super_admin_scope)]) -> dict[str, str]:
        return {"scope": "super_admin"}

    app.include_router(router)
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _token(codec: AccessTokenCodec, user_id: UUID, role: Role, trainer_id: UUID | None = None) -> str:
    return codec.issue(user_id=user_id, role=role, trainer_id=trainer_id, family_id=uuid4())


async def test__principal__missing_or_garbage_token_is_401(probe: AsyncClient) -> None:
    missing = await probe.get("/probe/gated")
    garbage = await probe.get("/probe/gated", headers=bearer("not-a-jwt"))

    assert [missing.status_code, garbage.status_code] == [HTTPStatus.UNAUTHORIZED] * 2
    assert missing.json()["error_code"] == "UNAUTHENTICATED"


async def test__principal__valid_token_resolves_and_is_cached(
    probe: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, codec: AccessTokenCodec, redis: object
) -> None:
    user = await create_user(db_session, hasher, role=Role.PLAYER)

    response = await probe.get("/probe/gated", headers=bearer(await _token(codec, user.id, Role.PLAYER)))

    assert (response.status_code, response.json()) == (HTTPStatus.OK, {"role": "player"})
    assert await redis.exists(f"principal:{user.id}") == 1  # type: ignore[attr-defined]


async def test__principal__inactive_user_and_role_mismatch_are_401(
    probe: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, codec: AccessTokenCodec
) -> None:
    inactive = await create_user(db_session, hasher, email="i@example.com", status=UserStatus.INACTIVE)
    player = await create_user(db_session, hasher, email="p@example.com", role=Role.PLAYER)

    inactive_response = await probe.get("/probe/gated", headers=bearer(await _token(codec, inactive.id, Role.PLAYER)))
    stale_role = await probe.get("/probe/gated", headers=bearer(await _token(codec, player.id, Role.SUPER_ADMIN)))

    assert [inactive_response.status_code, stale_role.status_code] == [HTTPStatus.UNAUTHORIZED] * 2


async def test__principal__expired_token_is_401(
    probe: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, codec: AccessTokenCodec, clock: FrozenClock
) -> None:
    user = await create_user(db_session, hasher)
    token = await _token(codec, user.id, Role.PLAYER)

    clock.advance(timedelta(minutes=15))

    assert (await probe.get("/probe/gated", headers=bearer(token))).status_code == HTTPStatus.UNAUTHORIZED


async def test__principal__token_with_act_claim_is_rejected_until_p3(
    probe: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, codec: AccessTokenCodec
) -> None:
    user = await create_user(db_session, hasher)
    token = codec.issue(user_id=user.id, role=Role.PLAYER, trainer_id=None, family_id=uuid4(), act=uuid4())

    assert (await probe.get("/probe/gated", headers=bearer(token))).status_code == HTTPStatus.UNAUTHORIZED


async def test__forced_password_change__blocks_gated_but_not_exempt_routes(
    probe: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, codec: AccessTokenCodec
) -> None:
    user = await create_user(db_session, hasher, must_change_password=True)
    headers = bearer(await _token(codec, user.id, Role.PLAYER))

    gated = await probe.get("/probe/gated", headers=headers)
    exempt = await probe.get("/probe/exempt", headers=headers)

    assert (gated.status_code, gated.json()["error_code"]) == (HTTPStatus.FORBIDDEN, "PASSWORD_CHANGE_REQUIRED")
    assert exempt.status_code == HTTPStatus.OK


async def test__require_role__rejects_other_roles_with_403(
    probe: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, codec: AccessTokenCodec
) -> None:
    player = await create_user(db_session, hasher, role=Role.PLAYER)

    response = await probe.get("/probe/trainer-only", headers=bearer(await _token(codec, player.id, Role.PLAYER)))

    assert (response.status_code, response.json()["error_code"]) == (HTTPStatus.FORBIDDEN, "FORBIDDEN")


async def test__tenant_scope__trainer_resolves_and_player_without_context_gets_404(
    probe: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, codec: AccessTokenCodec
) -> None:
    trainer = await create_user(db_session, hasher, email="t@example.com", role=Role.TRAINER)
    player = await create_user(db_session, hasher, email="p@example.com", role=Role.PLAYER)

    ok = await probe.get("/probe/tenant", headers=bearer(await _token(codec, trainer.id, Role.TRAINER, trainer.id)))
    denied = await probe.get("/probe/tenant", headers=bearer(await _token(codec, player.id, Role.PLAYER)))
    foreign = await probe.get("/probe/tenant", headers=bearer(await _token(codec, trainer.id, Role.TRAINER, uuid4())))

    assert ok.json() == {"trainer_id": str(trainer.id)}
    assert [denied.status_code, foreign.status_code] == [HTTPStatus.NOT_FOUND] * 2
    assert denied.json()["error_code"] == "CONTEXT_NOT_LINKED"


async def test__super_admin_scope__only_super_admin(
    probe: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, codec: AccessTokenCodec
) -> None:
    admin = await create_user(db_session, hasher, email="a@example.com", role=Role.SUPER_ADMIN)
    trainer = await create_user(db_session, hasher, email="t@example.com", role=Role.TRAINER)

    allowed = await probe.get("/probe/admin", headers=bearer(await _token(codec, admin.id, Role.SUPER_ADMIN)))
    denied = await probe.get("/probe/admin", headers=bearer(await _token(codec, trainer.id, Role.TRAINER, trainer.id)))

    assert (allowed.status_code, denied.status_code) == (HTTPStatus.OK, HTTPStatus.FORBIDDEN)


async def test__principal__default_rate_limit_is_300_per_minute(
    probe: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, codec: AccessTokenCodec
) -> None:
    user = await create_user(db_session, hasher)
    headers = bearer(await _token(codec, user.id, Role.PLAYER))

    statuses = [(await probe.get("/probe/exempt", headers=headers)).status_code for _ in range(301)]

    assert statuses[:300] == [HTTPStatus.OK] * 300
    assert statuses[300] == HTTPStatus.TOO_MANY_REQUESTS
```

**Step 2: Run:** `uv run pytest tests/unit/test_principal_cache.py tests/e2e/test_principal_deps.py` — Expected: FAIL (`src.services.principal_cache`, `src.api.deps`, `src.main` missing).

**Step 3: Implement**

```python
# src/services/principal_cache.py
from dataclasses import dataclass
from json import dumps, loads
from uuid import UUID

from redis.asyncio import Redis

from src.models.enums import Role, UserStatus


@dataclass(frozen=True)
class PrincipalState:
    role: Role
    status: UserStatus
    must_change_password: bool
    email_verified: bool
    context_valid: bool


class PrincipalCache:
    """One hash per user (decision A4): HSET per tenant context, DEL drops them all."""

    def __init__(self, redis: Redis, *, ttl_seconds: int) -> None:
        self._redis = redis
        self._ttl = ttl_seconds

    async def get(self, user_id: UUID, trainer_id: UUID | None) -> PrincipalState | None:
        raw = await self._redis.hget(_key(user_id), _field(trainer_id))
        if raw is None:
            return None
        fields = loads(raw)
        return PrincipalState(
            Role(fields["role"]), UserStatus(fields["status"]), bool(fields["must_change_password"]),
            bool(fields["email_verified"]), bool(fields["context_valid"]),
        )

    async def set(self, user_id: UUID, trainer_id: UUID | None, state: PrincipalState) -> None:
        payload = dumps({
            "role": state.role.value, "status": state.status.value,
            "must_change_password": state.must_change_password,
            "email_verified": state.email_verified, "context_valid": state.context_valid,
        })
        async with self._redis.pipeline(transaction=True) as pipeline:
            pipeline.hset(_key(user_id), _field(trainer_id), payload)
            pipeline.expire(_key(user_id), self._ttl)
            await pipeline.execute()

    async def invalidate(self, user_id: UUID) -> None:
        await self._redis.delete(_key(user_id))


def _key(user_id: UUID) -> str:
    return f"principal:{user_id}"


def _field(trainer_id: UUID | None) -> str:
    return str(trainer_id) if trainer_id else "-"
```

```python
# src/api/state.py
from collections.abc import Callable
from dataclasses import dataclass

from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncEngine

from src.core.config import Settings
from src.core.ports import Clock, JobQueue
from src.core.security import AccessTokenCodec, PasswordHasher
from src.db.session import SessionFactory


@dataclass
class AppState:
    settings: Settings
    session_factory: SessionFactory
    redis: Redis
    clock: Clock
    hasher: PasswordHasher
    codec: AccessTokenCodec
    job_queue_factory: Callable[[], JobQueue]
    engine: AsyncEngine | None = None
```

```python
# src/api/deps.py
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Annotated
from uuid import UUID

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.state import AppState
from src.core.context import RequestContext
from src.core.errors import DomainError, ErrorCode
from src.core.rate_limit import DEFAULT_PER_IP, DEFAULT_PER_PRINCIPAL, RateLimiter
from src.core.security import hmac_hash
from src.models.enums import Role, UserStatus
from src.repositories.users import UserRepository
from src.services.principal_cache import PrincipalCache, PrincipalState
from src.services.tenancy import TenantContextService

_bearer = HTTPBearer(auto_error=False)


@dataclass(frozen=True)
class Principal:
    user_id: UUID
    role: Role
    trainer_id: UUID | None
    family_id: UUID
    act: UUID | None
    must_change_password: bool
    email_verified: bool
    context_valid: bool


@dataclass(frozen=True)
class TenantScope:
    trainer_id: UUID


@dataclass(frozen=True)
class SuperAdminScope:
    """Explicit marker: this endpoint is cross-tenant on purpose (FR-012)."""


def get_state(request: Request) -> AppState:
    state: AppState = request.app.state.app_state
    return state


StateDep = Annotated[AppState, Depends(get_state)]


async def get_session(state: StateDep) -> AsyncIterator[AsyncSession]:
    async with state.session_factory() as session:
        yield session


SessionDep = Annotated[AsyncSession, Depends(get_session)]


def get_request_context(request: Request, state: StateDep) -> RequestContext:
    ip = request.client.host if request.client else "unknown"
    user_agent = request.headers.get("user-agent", "")
    salt = state.settings.hash_salt.get_secret_value()
    return RequestContext(
        ip=ip, ip_hash=hmac_hash(ip, salt),
        ua_hash=hmac_hash(user_agent, salt) if user_agent else None,
        request_id=str(getattr(request.state, "request_id", "")) or None,
    )


RequestContextDep = Annotated[RequestContext, Depends(get_request_context)]


async def ip_rate_limit(state: StateDep, ctx: RequestContextDep) -> None:
    """Default limit for unauthenticated routes (decision A3)."""
    await RateLimiter(state.redis, state.clock).hit(DEFAULT_PER_IP, ctx.ip)


async def get_principal(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
    state: StateDep,
    session: SessionDep,
) -> Principal:
    """Authenticated caller, WITHOUT the forced-password-change gate (GET /me, POST /me/password, POST /auth/logout)."""
    if credentials is None:
        raise _unauthenticated()
    claims = state.codec.decode(credentials.credentials)
    if claims.act is not None:
        raise _unauthenticated()  # impersonation arrives in P3 (decision A6); fail closed until then
    user_state = await _load_state(state, session, claims.user_id, claims.trainer_id)
    if user_state is None or user_state.status is not UserStatus.ACTIVE or user_state.role is not claims.role:
        raise _unauthenticated()
    await RateLimiter(state.redis, state.clock).hit(DEFAULT_PER_PRINCIPAL, str(claims.user_id))
    return Principal(
        user_id=claims.user_id, role=user_state.role, trainer_id=claims.trainer_id,
        family_id=claims.family_id, act=claims.act,
        must_change_password=user_state.must_change_password,
        email_verified=user_state.email_verified, context_valid=user_state.context_valid,
    )


async def get_gated_principal(principal: Annotated[Principal, Depends(get_principal)]) -> Principal:
    if principal.must_change_password:
        raise DomainError(ErrorCode.PASSWORD_CHANGE_REQUIRED, "Password change required.")
    return principal


def require_role(*roles: Role) -> Callable[[Principal], Awaitable[Principal]]:
    async def dependency(principal: Annotated[Principal, Depends(get_gated_principal)]) -> Principal:
        if principal.role not in roles:
            raise DomainError(ErrorCode.FORBIDDEN, "Operation not permitted.")
        return principal

    return dependency


async def require_tenant_scope(
    principal: Annotated[Principal, Depends(get_gated_principal)],
) -> TenantScope:
    """The tenant comes from the token only. A stale or foreign context is a 404, never a 403 (FR-012)."""
    if principal.trainer_id is None or not principal.context_valid:
        raise DomainError(ErrorCode.CONTEXT_NOT_LINKED, "No active link to this trainer.")
    return TenantScope(principal.trainer_id)


async def require_super_admin_scope(
    _: Annotated[Principal, Depends(require_role(Role.SUPER_ADMIN))],
) -> SuperAdminScope:
    return SuperAdminScope()


async def _load_state(
    state: AppState, session: AsyncSession, user_id: UUID, trainer_id: UUID | None
) -> PrincipalState | None:
    cache = PrincipalCache(state.redis, ttl_seconds=state.settings.principal_cache_ttl_seconds)
    cached = await cache.get(user_id, trainer_id)
    if cached is not None:
        return cached
    # Short read transaction on the request session so a later service begin() starts clean.
    async with session.begin():
        user = await UserRepository(session).get_by_id(user_id)
        if user is None:
            return None
        loaded = PrincipalState(
            role=user.role, status=user.status, must_change_password=user.must_change_password,
            email_verified=user.is_email_verified,
            context_valid=await TenantContextService().is_valid(user, trainer_id),
        )
    await cache.set(user_id, trainer_id, loaded)
    return loaded


def _unauthenticated() -> DomainError:
    return DomainError(ErrorCode.UNAUTHENTICATED, "Authentication required.")
```

`src/main.py` is created in Task 17; to run the Task 15 tests now, create the minimal factory first:

```python
# src/main.py (minimal version; Task 17 extends it)
from fastapi import FastAPI

from src.api.errors import register_exception_handlers
from src.api.middleware import request_id_middleware
from src.api.state import AppState


def create_app(state: AppState | None = None) -> FastAPI:
    app = FastAPI(title="Identity Service", openapi_url="/api/v1/openapi.json")
    if state is not None:
        app.state.app_state = state
    app.middleware("http")(request_id_middleware)
    register_exception_handlers(app)
    return app
```

**Step 4: Run:** `uv run pytest tests/unit/test_principal_cache.py tests/e2e/test_principal_deps.py && uv run mypy src tests` — Expected: PASS. If the 300-request rate-limit test is too slow, it is fine to lower nothing: 301 requests against fakeredis and one session are a few seconds.

**Step 5: Commit**

```bash
git add src tests
git commit -m "feat(api): add principal cache, AppState and deps (principal, role, tenant, super-admin scope)" -m "Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

---

### Task 16: AuthService (login, refresh, logout) and service factory

**Files:**
- Create: `src/services/auth.py`, `src/services/factory.py`
- Test: `tests/integration/test_auth_service_sessions.py`

Rules implemented here: password verification and hashing run outside DB transactions; the failure path always costs one hash (dummy verify); the reuse branch commits the family revocation and then raises.

**Step 1: Write the failing tests**

```python
# tests/integration/test_auth_service_sessions.py
from asyncio import gather

from fakeredis import FakeAsyncRedis
from pytest import fixture, mark, raises
from sqlalchemy.ext.asyncio import AsyncSession, AsyncEngine, async_sessionmaker

from src.core.config import Settings
from src.core.context import RequestContext
from src.core.errors import DomainError, ErrorCode
from src.core.security import AccessTokenCodec, PasswordHasher
from src.models.enums import Role, UserStatus
from src.services.auth import AuthService
from src.services.factory import build_auth_service
from tests.conftest import STRONG_PASSWORD
from tests.fakes.clock import FrozenClock
from tests.fakes.queue import InMemoryJobQueue
from tests.helpers import create_user

pytestmark = mark.integration

_CTX = RequestContext(ip="203.0.113.7", ip_hash="iph", ua_hash="uah", request_id="req-12345678")


@fixture
def hasher(settings: Settings) -> PasswordHasher:
    return PasswordHasher(time_cost=1, memory_cost_kib=8, parallelism=1)


@fixture
def codec(settings: Settings, clock: FrozenClock) -> AccessTokenCodec:
    return AccessTokenCodec(signing_key="k" * 32, kid="k1", ttl=settings.access_ttl, clock=clock)


def _service(
    session: AsyncSession, settings: Settings, clock: FrozenClock, hasher: PasswordHasher,
    codec: AccessTokenCodec, redis: FakeAsyncRedis, queue: InMemoryJobQueue,
) -> AuthService:
    return build_auth_service(
        session=session, queue=queue, clock=clock, hasher=hasher, codec=codec, redis=redis, settings=settings
    )


async def test__auth_service__login_returns_tokens_and_stamps_last_login(
    db_session: AsyncSession, settings: Settings, clock: FrozenClock, hasher: PasswordHasher,
    codec: AccessTokenCodec,
) -> None:
    trainer = await create_user(db_session, hasher, role=Role.TRAINER)
    service = _service(db_session, settings, clock, hasher, codec, FakeAsyncRedis(), InMemoryJobQueue())

    result = await service.login(trainer.email, STRONG_PASSWORD, _CTX)

    assert result.user.id == trainer.id
    assert result.tokens.trainer_id == trainer.id  # trainer's default context is its own id
    assert codec.decode(result.tokens.access_token).user_id == trainer.id
    assert result.user.last_login_at == clock.now()


async def test__auth_service__login_failures_share_one_error_and_always_hash(
    db_session: AsyncSession, settings: Settings, clock: FrozenClock, hasher: PasswordHasher,
    codec: AccessTokenCodec, mocker: object,
) -> None:
    await create_user(db_session, hasher, email="active@example.com")
    await create_user(db_session, hasher, email="gone@example.com", status=UserStatus.INACTIVE)
    service = _service(db_session, settings, clock, hasher, codec, FakeAsyncRedis(), InMemoryJobQueue())
    dummy = mocker.spy(hasher, "dummy_verify")  # type: ignore[attr-defined]

    errors: list[DomainError] = []
    for identifier, password in (
        ("nobody@example.com", STRONG_PASSWORD), ("active@example.com", "wrong-password-123"),
        ("gone@example.com", STRONG_PASSWORD),
    ):
        with raises(DomainError) as error:
            await service.login(identifier, password, _CTX)
        errors.append(error.value)

    assert {(e.code, e.message) for e in errors} == {(ErrorCode.INVALID_CREDENTIALS, "Invalid credentials.")}
    assert dummy.call_count == 1  # unknown account only; the other two verified the real hash


async def test__auth_service__refresh_rotation_and_reuse_revokes_family_durably(
    db_session: AsyncSession, settings: Settings, clock: FrozenClock, hasher: PasswordHasher,
    codec: AccessTokenCodec,
) -> None:
    user = await create_user(db_session, hasher)
    service = _service(db_session, settings, clock, hasher, codec, FakeAsyncRedis(), InMemoryJobQueue())
    first = (await service.login(user.email, STRONG_PASSWORD, _CTX)).tokens
    second = await service.refresh(first.refresh_token, _CTX)
    clock.advance(timedelta(seconds=settings.refresh_grace_seconds + 1))

    with raises(DomainError) as reuse:
        await service.refresh(first.refresh_token, _CTX)
    with raises(DomainError) as after:
        await service.refresh(second.refresh_token, _CTX)

    assert reuse.value.code is ErrorCode.REFRESH_REUSE_DETECTED
    assert after.value.code is ErrorCode.REFRESH_INVALID  # revocation survived the raised error


async def test__auth_service__logout_revokes_only_callers_family(
    db_session: AsyncSession, settings: Settings, clock: FrozenClock, hasher: PasswordHasher,
    codec: AccessTokenCodec,
) -> None:
    user = await create_user(db_session, hasher)
    other = await create_user(db_session, hasher, email="other@example.com")
    service = _service(db_session, settings, clock, hasher, codec, FakeAsyncRedis(), InMemoryJobQueue())
    mine = (await service.login(user.email, STRONG_PASSWORD, _CTX)).tokens
    theirs = (await service.login(other.email, STRONG_PASSWORD, _CTX)).tokens

    await service.logout(other.id, mine.refresh_token)  # not the caller's token: no effect
    await service.logout(user.id, mine.refresh_token)

    await service.refresh(theirs.refresh_token, _CTX)
    with raises(DomainError) as error:
        await service.refresh(mine.refresh_token, _CTX)
    assert error.value.code is ErrorCode.REFRESH_INVALID


async def test__auth_service__concurrent_refresh_of_one_token_never_trips_reuse_detection(
    migrated_engine: AsyncEngine, settings: Settings, clock: FrozenClock, hasher: PasswordHasher,
    codec: AccessTokenCodec,
) -> None:
    factory = async_sessionmaker(migrated_engine, expire_on_commit=False)
    redis = FakeAsyncRedis()
    async with factory() as seed_session:
        user = await create_user(seed_session, hasher, email="race@example.com")
        seeded = _service(seed_session, settings, clock, hasher, codec, redis, InMemoryJobQueue())
        presented = (await seeded.login(user.email, STRONG_PASSWORD, _CTX)).tokens.refresh_token

    async def attempt() -> str:
        async with factory() as session:
            service = _service(session, settings, clock, hasher, codec, redis, InMemoryJobQueue())
            return (await service.refresh(presented, _CTX)).refresh_token

    results = await gather(attempt(), attempt())

    assert results[0] == results[1]  # one rotation, one grace replay, no REFRESH_REUSE_DETECTED
```

Clean up in the third test: replace the odd `clock.advance(...)` line with `clock.advance(timedelta(seconds=settings.refresh_grace_seconds + 1))` and import `timedelta` normally. The concurrency test commits real rows; add a teardown fixture in `tests/integration/conftest.py` that truncates after tests using `migrated_engine` directly:

```python
@fixture
async def clean_committed_data(migrated_engine: AsyncEngine) -> AsyncIterator[None]:
    yield
    async with migrated_engine.begin() as connection:
        await connection.execute(text("TRUNCATE audit_log, one_time_tokens, refresh_tokens, profiles, users CASCADE"))
```

and add `clean_committed_data` to that test's parameters.

**Step 2: Run:** `uv run pytest tests/integration/test_auth_service_sessions.py` — Expected: FAIL `ModuleNotFoundError: src.services.auth`.

**Step 3: Implement**

```python
# src/services/auth.py
from dataclasses import dataclass
from uuid import UUID

from src.core.config import Settings
from src.core.context import RequestContext
from src.core.errors import DomainError, ErrorCode
from src.core.ports import Clock
from src.core.rate_limit import LOGIN_PER_IDENTIFIER, LOGIN_PER_IP, RateLimiter
from src.core.security import PasswordHasher, hash_token
from src.db.session import UnitOfWork
from src.models.enums import UserStatus
from src.models.identity import RefreshToken, User
from src.repositories.refresh_tokens import RefreshTokenRepository
from src.repositories.users import UserRepository
from src.services.principal_cache import PrincipalCache
from src.services.sessions import IssuedTokens, RotationInvalid, RotationReuse, SessionService
from src.services.tenancy import TenantContextService


@dataclass(frozen=True)
class AuthResult:
    user: User
    tokens: IssuedTokens


class AuthService:
    """Entrypoint service: owns transactions. Collaborators (SessionService, repositories) never begin one."""

    def __init__(
        self, *, uow: UnitOfWork, users: UserRepository, refresh_tokens: RefreshTokenRepository,
        sessions: SessionService, tenancy: TenantContextService, hasher: PasswordHasher,
        limiter: RateLimiter, principal_cache: PrincipalCache, clock: Clock, settings: Settings,
    ) -> None:
        self._uow = uow
        self._users = users
        self._refresh_tokens = refresh_tokens
        self._sessions = sessions
        self._tenancy = tenancy
        self._hasher = hasher
        self._limiter = limiter
        self._cache = principal_cache
        self._clock = clock
        self._settings = settings

    async def login(self, identifier: str, password: str, ctx: RequestContext) -> AuthResult:
        await self._limiter.hit(LOGIN_PER_IP, ctx.ip)
        await self._limiter.hit(LOGIN_PER_IDENTIFIER, identifier)
        async with self._uow.begin():
            user = await self._users.find_by_login(identifier)
        password_ok = await self._verify_or_dummy(user, password)  # outside any transaction
        if user is None or not password_ok or user.status is not UserStatus.ACTIVE:
            raise DomainError(ErrorCode.INVALID_CREDENTIALS, "Invalid credentials.")
        async with self._uow.begin():
            user.last_login_at = self._clock.now()
            trainer_id = await self._tenancy.default_trainer_id(user)
            tokens = await self._sessions.issue_pair(user, trainer_id=trainer_id, ctx=ctx)
        return AuthResult(user, tokens)

    async def refresh(self, presented: str, ctx: RequestContext) -> IssuedTokens:
        async with self._uow.begin():
            result = await self._refresh_in_transaction(presented, ctx)
        # Raise only after the transaction committed, otherwise the family revocation would roll back.
        if isinstance(result, DomainError):
            raise result
        return result

    async def logout(self, user_id: UUID, presented: str) -> None:
        async with self._uow.begin():
            row = await self._refresh_tokens.get_by_hash(hash_token(presented))
            if row is not None and row.user_id == user_id:
                await self._sessions.revoke_family(row.family_id)

    async def _refresh_in_transaction(
        self, presented: str, ctx: RequestContext
    ) -> IssuedTokens | DomainError:
        outcome = await self._sessions.rotate(presented, ctx=ctx, guard=self._may_refresh)
        if isinstance(outcome, RotationInvalid):
            return DomainError(ErrorCode.REFRESH_INVALID, "Invalid refresh token.")
        if isinstance(outcome, RotationReuse):
            return DomainError(ErrorCode.REFRESH_REUSE_DETECTED, "Session revoked. Sign in again.")
        user = await self._users.get_by_id(outcome.user_id)
        if user is None:
            return DomainError(ErrorCode.REFRESH_INVALID, "Invalid refresh token.")
        return self._sessions.access_for(
            user, family_id=outcome.family_id, trainer_id=outcome.trainer_id,
            refresh_token=outcome.refresh_token,
        )

    async def _may_refresh(self, token: RefreshToken) -> bool:
        """Checked before a token is consumed, so a refused refresh leaves the token usable (e.g. for switch-context in P2)."""
        user = await self._users.get_by_id(token.user_id)
        return (
            user is not None
            and user.status is UserStatus.ACTIVE
            and await self._tenancy.is_valid(user, token.trainer_id)
        )

    async def _verify_or_dummy(self, user: User | None, password: str) -> bool:
        if user is None:
            await self._hasher.dummy_verify(password)
            return False
        return await self._hasher.verify(user.password_hash, password)
```

```python
# src/services/factory.py
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.config import Settings
from src.core.ports import Clock, JobQueue
from src.core.rate_limit import RateLimiter
from src.core.security import AccessTokenCodec, PasswordHasher
from src.db.session import UnitOfWork
from src.repositories.audit import AuditRepository
from src.repositories.refresh_tokens import RefreshTokenRepository
from src.repositories.users import UserRepository
from src.services.audit import AuditService
from src.services.auth import AuthService
from src.services.principal_cache import PrincipalCache
from src.services.sessions import SessionService
from src.services.tenancy import TenantContextService
from datetime import timedelta


def build_auth_service(
    *, session: AsyncSession, queue: JobQueue, clock: Clock, hasher: PasswordHasher,
    codec: AccessTokenCodec, redis: Redis, settings: Settings,
) -> AuthService:
    """Single construction point used by the API dependencies and by tests."""
    refresh_tokens = RefreshTokenRepository(session)
    audit = AuditService(AuditRepository(session), clock)
    sessions = SessionService(
        tokens=refresh_tokens, audit=audit, codec=codec, clock=clock,
        refresh_ttl=settings.refresh_ttl, grace=timedelta(seconds=settings.refresh_grace_seconds),
    )
    return AuthService(
        uow=UnitOfWork(session, queue), users=UserRepository(session), refresh_tokens=refresh_tokens,
        sessions=sessions, tenancy=TenantContextService(), hasher=hasher,
        limiter=RateLimiter(redis, clock),
        principal_cache=PrincipalCache(redis, ttl_seconds=settings.principal_cache_ttl_seconds),
        clock=clock, settings=settings,
    )
```

Move the `timedelta` import to the sorted import block when committing (ruff `I001` will tell you). `AuthService` receives `AuditService` and `OneTimeTokenRepository` in Task 18; the factory grows then.

**Step 4: Run:** `uv run pytest tests/integration/test_auth_service_sessions.py && uv run mypy src tests` — Expected: PASS. A hang in the concurrency test means a session kept a transaction open; both attempts must use independent sessions as written.

**Step 5: Commit**

```bash
git add src/services tests
git commit -m "feat(services): add AuthService login, refresh and logout with durable reuse revocation" -m "Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

---

### Task 17: Auth routes (login, refresh, logout) and the app factory

**Files:**
- Create: `src/api/v1/auth/schemas.py`, `src/api/v1/auth/routes.py`, `src/api/v1/router.py`, `src/api/v1/common/responses.py`, `src/api/lifespan.py`
- Modify: `src/main.py`, `src/api/deps.py` (add `get_auth_service`)
- Test: `tests/e2e/test_auth_session_routes.py`

**Step 1: Write the failing tests**

```python
# tests/e2e/test_auth_session_routes.py
from datetime import timedelta
from http import HTTPStatus

from httpx import AsyncClient
from pytest import mark
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.security import PasswordHasher
from src.models.enums import UserStatus
from tests.conftest import STRONG_PASSWORD
from tests.e2e.conftest import bearer
from tests.fakes.clock import FrozenClock
from tests.helpers import create_user

pytestmark = mark.integration

_LOGIN = "/api/v1/auth/login"
_REFRESH = "/api/v1/auth/refresh"
_LOGOUT = "/api/v1/auth/logout"


async def test__login__returns_auth_response(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    user = await create_user(db_session, hasher, email="player@example.com")

    response = await client.post(_LOGIN, json={"identifier": "player@example.com", "password": STRONG_PASSWORD})

    body = response.json()
    assert response.status_code == HTTPStatus.OK
    assert body["token_type"] == "bearer" and body["expires_in"] == 900 and body["trainer_id"] is None
    assert body["user"] == {
        "id": str(user.id), "email": "player@example.com", "role": "player", "status": "active",
        "email_verified": False, "must_change_password": False,
    }
    assert set(body) == {"access_token", "refresh_token", "token_type", "expires_in", "trainer_id", "user"}


async def test__login__failures_are_indistinguishable(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    await create_user(db_session, hasher, email="a@example.com")
    await create_user(db_session, hasher, email="b@example.com", status=UserStatus.INACTIVE)

    bodies = []
    for identifier in ("a@example.com", "b@example.com", "ghost@example.com"):
        password = "wrong-password-123" if identifier == "a@example.com" else STRONG_PASSWORD
        response = await client.post(_LOGIN, json={"identifier": identifier, "password": password})
        assert response.status_code == HTTPStatus.UNAUTHORIZED
        bodies.append({key: value for key, value in response.json().items() if key != "request_id"})

    assert bodies[0] == bodies[1] == bodies[2]
    assert bodies[0]["error_code"] == "INVALID_CREDENTIALS"


async def test__login__rejects_unknown_fields(client: AsyncClient) -> None:
    response = await client.post(_LOGIN, json={"identifier": "a", "password": "b", "role": "super_admin"})

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert response.json()["error_code"] == "VALIDATION_ERROR"


async def test__login__is_limited_to_five_per_minute_per_identifier(client: AsyncClient) -> None:
    statuses = [
        (await client.post(_LOGIN, json={"identifier": "x@example.com", "password": "pw"})).status_code
        for _ in range(6)
    ]

    assert statuses == [HTTPStatus.UNAUTHORIZED] * 5 + [HTTPStatus.TOO_MANY_REQUESTS]


async def test__login__ip_limit_blocks_the_eleventh_attempt(client: AsyncClient) -> None:
    statuses = [
        (await client.post(_LOGIN, json={"identifier": f"user{index}@example.com", "password": "pw"})).status_code
        for index in range(11)
    ]

    assert statuses[:10] == [HTTPStatus.UNAUTHORIZED] * 10
    assert statuses[10] == HTTPStatus.TOO_MANY_REQUESTS


async def test__refresh__rotates_replays_in_grace_and_detects_reuse(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, clock: FrozenClock
) -> None:
    await create_user(db_session, hasher, email="player@example.com")
    login = (await client.post(_LOGIN, json={"identifier": "player@example.com", "password": STRONG_PASSWORD})).json()

    first = await client.post(_REFRESH, json={"refresh_token": login["refresh_token"]})
    retry = await client.post(_REFRESH, json={"refresh_token": login["refresh_token"]})
    clock.advance(timedelta(seconds=6))
    reuse = await client.post(_REFRESH, json={"refresh_token": login["refresh_token"]})
    successor = await client.post(_REFRESH, json={"refresh_token": first.json()["refresh_token"]})

    assert first.status_code == retry.status_code == HTTPStatus.OK
    assert retry.json()["refresh_token"] == first.json()["refresh_token"]
    assert (reuse.status_code, reuse.json()["error_code"]) == (HTTPStatus.UNAUTHORIZED, "REFRESH_REUSE_DETECTED")
    assert successor.json()["error_code"] == "REFRESH_INVALID"
    assert set(first.json()) == {"access_token", "refresh_token", "token_type", "expires_in", "trainer_id"}


async def test__logout__returns_204_and_revokes_the_family(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    await create_user(db_session, hasher, email="player@example.com")
    login = (await client.post(_LOGIN, json={"identifier": "player@example.com", "password": STRONG_PASSWORD})).json()

    logout = await client.post(_LOGOUT, json={"refresh_token": login["refresh_token"]}, headers=bearer(login["access_token"]))
    refresh = await client.post(_REFRESH, json={"refresh_token": login["refresh_token"]})
    unknown = await client.post(_LOGOUT, json={"refresh_token": "u" * 43}, headers=bearer(login["access_token"]))

    assert (logout.status_code, unknown.status_code) == (HTTPStatus.NO_CONTENT, HTTPStatus.NO_CONTENT)
    assert refresh.json()["error_code"] == "REFRESH_INVALID"


async def test__logout__is_allowed_under_forced_password_change(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    await create_user(db_session, hasher, email="t@example.com", must_change_password=True)
    login = (await client.post(_LOGIN, json={"identifier": "t@example.com", "password": STRONG_PASSWORD})).json()

    response = await client.post(_LOGOUT, json={"refresh_token": login["refresh_token"]}, headers=bearer(login["access_token"]))

    assert response.status_code == HTTPStatus.NO_CONTENT


async def test__openapi__lists_p1_auth_paths(client: AsyncClient) -> None:
    schema = (await client.get("/api/v1/openapi.json")).json()

    assert {"/api/v1/auth/login", "/api/v1/auth/refresh", "/api/v1/auth/logout"} <= set(schema["paths"])
```

**Step 2: Run:** `uv run pytest tests/e2e/test_auth_session_routes.py` — Expected: FAIL (404 on `/api/v1/auth/login`, or import errors).

**Step 3: Implement**

```python
# src/api/v1/auth/schemas.py
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, EmailStr, Field

from src.api.v1.common.schemas import Password, Role, StrictRequest, UserStatus
from src.models.identity import User
from src.services.sessions import IssuedTokens

_TOKEN = Field(min_length=20, max_length=200)


class LoginRequest(StrictRequest):
    identifier: str = Field(min_length=1, max_length=255, description="Email, or username for child logins (D-07)")
    password: str = Field(min_length=1, max_length=128)


class RefreshRequest(StrictRequest):
    refresh_token: str = _TOKEN


class LogoutRequest(StrictRequest):
    refresh_token: str = _TOKEN


class PasswordResetRequest(StrictRequest):
    email: EmailStr


class PasswordResetConfirm(StrictRequest):
    token: str = _TOKEN
    new_password: Password


class VerifyEmailRequest(StrictRequest):
    token: str = _TOKEN


class SetupRequest(StrictRequest):
    token: str = _TOKEN
    new_password: Password


class AcceptedResponse(BaseModel):
    status: Literal["accepted"] = "accepted"


class TokenPair(BaseModel):
    access_token: str
    refresh_token: str
    token_type: Literal["bearer"] = "bearer"
    expires_in: int = Field(examples=[900], description="Access token TTL in seconds")
    trainer_id: UUID | None = Field(description="Tenant bound to the access token; null for super_admin")


class UserBrief(BaseModel):
    id: UUID
    email: EmailStr
    role: Role
    status: UserStatus
    email_verified: bool
    must_change_password: bool


class AuthResponse(TokenPair):
    user: UserBrief


def to_token_pair(tokens: IssuedTokens) -> TokenPair:
    return TokenPair(
        access_token=tokens.access_token, refresh_token=tokens.refresh_token,
        expires_in=tokens.expires_in, trainer_id=tokens.trainer_id,
    )


def to_user_brief(user: User) -> UserBrief:
    return UserBrief(
        id=user.id, email=user.email, role=user.role, status=user.status,
        email_verified=user.is_email_verified, must_change_password=user.must_change_password,
    )


def to_auth_response(user: User, tokens: IssuedTokens) -> AuthResponse:
    return AuthResponse(**to_token_pair(tokens).model_dump(), user=to_user_brief(user))
```

```python
# src/api/v1/common/responses.py
from typing import Any

from src.api.v1.common.schemas import ErrorResponse
from src.core.errors import ErrorCode, status_for


def error_responses(*codes: ErrorCode) -> dict[int | str, dict[str, Any]]:
    """OpenAPI `responses=` generated from the ErrorCode table so every code shows up (spec conventions)."""
    grouped: dict[int, list[str]] = {}
    for code in codes:
        status = status_for(code)
        if status is not None:
            grouped.setdefault(status.value, []).append(code.value)
    return {
        status: {"model": ErrorResponse, "description": ", ".join(sorted(names))}
        for status, names in grouped.items()
    }
```

```python
# src/api/v1/auth/routes.py
from typing import Annotated

from fastapi import APIRouter, Depends, Response
from http import HTTPStatus

from src.api.deps import (
    Principal, RequestContextDep, get_auth_service, get_principal, ip_rate_limit,
)
from src.api.v1.auth.schemas import (
    AuthResponse, LoginRequest, LogoutRequest, RefreshRequest, TokenPair, to_auth_response, to_token_pair,
)
from src.api.v1.common.responses import error_responses
from src.core.errors import ErrorCode
from src.services.auth import AuthService

router = APIRouter(prefix="/auth", tags=["auth"])

_AuthServiceDep = Annotated[AuthService, Depends(get_auth_service)]


@router.post(
    "/login", response_model=AuthResponse, summary="Sign in", operation_id="auth_login",
    responses=error_responses(ErrorCode.INVALID_CREDENTIALS, ErrorCode.VALIDATION_ERROR, ErrorCode.RATE_LIMITED),
)
async def login(body: LoginRequest, ctx: RequestContextDep, service: _AuthServiceDep) -> AuthResponse:
    result = await service.login(body.identifier, body.password, ctx)
    return to_auth_response(result.user, result.tokens)


@router.post(
    "/refresh", response_model=TokenPair, summary="Rotate the refresh token", operation_id="auth_refresh",
    description="Retry the same request on network failure within 5 s; after that a retry is treated as theft.",
    dependencies=[Depends(ip_rate_limit)],
    responses=error_responses(ErrorCode.REFRESH_INVALID, ErrorCode.REFRESH_REUSE_DETECTED, ErrorCode.RATE_LIMITED),
)
async def refresh(body: RefreshRequest, ctx: RequestContextDep, service: _AuthServiceDep) -> TokenPair:
    return to_token_pair(await service.refresh(body.refresh_token, ctx))


@router.post(
    "/logout", status_code=HTTPStatus.NO_CONTENT, response_class=Response, summary="Sign out",
    operation_id="auth_logout", responses=error_responses(ErrorCode.UNAUTHENTICATED),
)
async def logout(
    body: LogoutRequest, principal: Annotated[Principal, Depends(get_principal)], service: _AuthServiceDep
) -> Response:
    await service.logout(principal.user_id, body.refresh_token)
    return Response(status_code=HTTPStatus.NO_CONTENT)
```

Add to `src/api/deps.py` (after `ip_rate_limit`):

```python
from src.core.ports import JobQueue
from src.services.auth import AuthService
from src.services.factory import build_auth_service


def get_job_queue(state: StateDep) -> JobQueue:
    return state.job_queue_factory()  # one buffer per request


async def get_auth_service(
    state: StateDep, session: SessionDep, queue: Annotated[JobQueue, Depends(get_job_queue)]
) -> AuthService:
    return build_auth_service(
        session=session, queue=queue, clock=state.clock, hasher=state.hasher, codec=state.codec,
        redis=state.redis, settings=state.settings,
    )
```

(`get_job_queue` is called once per request by FastAPI's dependency cache, so the service and any other dependency share the same buffer.)

```python
# src/api/v1/router.py
from fastapi import APIRouter

from src.api.v1.auth.routes import router as auth_router

api_router = APIRouter()
api_router.include_router(auth_router)
```

```python
# src/api/lifespan.py  (exercised manually; excluded from coverage)
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from arq import create_pool
from arq.connections import RedisSettings
from fastapi import FastAPI
from redis.asyncio import Redis

from src.api.state import AppState
from src.core.clock import SystemClock
from src.core.config import get_settings
from src.core.logging import configure_logging
from src.core.security import AccessTokenCodec, PasswordHasher
from src.db.session import create_engine, create_session_factory
from src.integrations.arq_queue import ArqJobQueue


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    configure_logging()
    clock = SystemClock()
    engine = create_engine(settings.database_url)
    arq_pool = await create_pool(RedisSettings.from_dsn(settings.redis_url))
    app.state.app_state = AppState(
        settings=settings,
        session_factory=create_session_factory(engine),
        redis=Redis.from_url(settings.redis_url),
        clock=clock,
        hasher=PasswordHasher(
            time_cost=settings.argon2_time_cost, memory_cost_kib=settings.argon2_memory_cost_kib,
            parallelism=settings.argon2_parallelism, max_concurrency=settings.hashing_concurrency,
        ),
        codec=AccessTokenCodec(
            signing_key=settings.jwt_signing_key.get_secret_value(), kid=settings.jwt_kid,
            ttl=settings.access_ttl, clock=clock,
        ),
        job_queue_factory=lambda: ArqJobQueue(arq_pool),
        engine=engine,
    )
    try:
        yield
    finally:
        await app.state.app_state.redis.aclose()
        await arq_pool.aclose()
        await engine.dispose()
```

(`ArqJobQueue` is written in Task 20; if you prefer, create a stub that satisfies the Protocol now and fill it in then. Do not import `lifespan` from tests.)

```python
# src/main.py
from fastapi import FastAPI

from src.api.errors import register_exception_handlers
from src.api.lifespan import lifespan
from src.api.middleware import request_id_middleware
from src.api.state import AppState
from src.api.v1.router import api_router
from src.core.config import Settings, get_settings


def create_app(state: AppState | None = None) -> FastAPI:
    """Run with: uvicorn --factory src.main:create_app. Tests pass a prepared AppState and skip the lifespan."""
    settings: Settings = state.settings if state is not None else get_settings()
    app = FastAPI(
        title="Identity Service",
        openapi_url="/api/v1/openapi.json" if settings.docs_enabled else None,
        docs_url="/api/v1/docs" if settings.docs_enabled else None,
        redoc_url=None,
        lifespan=None if state is not None else lifespan,
    )
    if state is not None:
        app.state.app_state = state
    app.middleware("http")(request_id_middleware)
    register_exception_handlers(app)
    app.include_router(api_router, prefix="/api/v1")
    return app
```

**Step 4: Run:** `uv run pytest tests/e2e && uv run mypy src tests` — Expected: PASS. Reminder when the 11th-attempt test fails with 401 instead of 429: the per-IP rule counts every login attempt including failures; check `LOGIN_PER_IP` is hit before the identifier rule.

**Step 5: Commit**

```bash
git add src tests
git commit -m "feat(api): add login, refresh and logout routes and the app factory" -m "Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

---

### Task 18: Password reset, email verification, resend, trainer setup

**Files:**
- Modify: `src/services/auth.py`, `src/services/factory.py`, `src/api/v1/auth/routes.py`
- Test: `tests/integration/test_auth_service_tokens.py`, `tests/e2e/test_auth_token_routes.py`

Behaviour (spec sections `password-reset/request|confirm`, `verify-email`, `verify-email/resend`, `setup`): one-time tokens are issued in the same transaction as the job enqueue, only the latest per `(user, purpose)` works, consuming a token happens in the same transaction as its effect, wrong/used/expired tokens give identical `TOKEN_INVALID`. Raw tokens go to the job as arguments (decision A2).

**Step 1: Write the failing tests**

```python
# tests/e2e/test_auth_token_routes.py
from datetime import timedelta
from http import HTTPStatus
from uuid import uuid7

from httpx import AsyncClient
from pytest import mark
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.ports import JobName
from src.core.security import PasswordHasher
from src.models.audit import AuditLog
from src.models.enums import Role, UserStatus
from src.models.identity import OneTimeToken
from tests.conftest import STRONG_PASSWORD
from tests.e2e.conftest import bearer
from tests.fakes.clock import FrozenClock
from tests.fakes.queue import InMemoryJobQueue
from tests.helpers import create_user, read

pytestmark = mark.integration

_NEW_PASSWORD = "another-strong-passphrase-77"
_RESET = "/api/v1/auth/password-reset"


async def _token_from_queue(queue: InMemoryJobQueue, job: JobName) -> str:
    return str(next(item for item in reversed(queue.sent) if item.job is job).kwargs["token"])


async def test__password_reset__request_is_always_202_and_enqueues_only_for_known_active_users(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, job_queue: InMemoryJobQueue
) -> None:
    await create_user(db_session, hasher, email="known@example.com")

    known = await client.post(f"{_RESET}/request", json={"email": "known@example.com"})
    unknown = await client.post(f"{_RESET}/request", json={"email": "ghost@example.com"})

    assert (known.status_code, known.json()) == (HTTPStatus.ACCEPTED, {"status": "accepted"})
    assert (unknown.status_code, unknown.json()) == (known.status_code, known.json())
    assert [item.job for item in job_queue.sent] == [JobName.SEND_PASSWORD_RESET]


async def test__password_reset__confirm_changes_password_revokes_sessions_and_is_single_use(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, job_queue: InMemoryJobQueue
) -> None:
    await create_user(db_session, hasher, email="known@example.com")
    login = (await client.post("/api/v1/auth/login", json={"identifier": "known@example.com", "password": STRONG_PASSWORD})).json()
    await client.post(f"{_RESET}/request", json={"email": "known@example.com"})
    token = await _token_from_queue(job_queue, JobName.SEND_PASSWORD_RESET)

    confirm = await client.post(f"{_RESET}/confirm", json={"token": token, "new_password": _NEW_PASSWORD})
    again = await client.post(f"{_RESET}/confirm", json={"token": token, "new_password": _NEW_PASSWORD})
    old_refresh = await client.post("/api/v1/auth/refresh", json={"refresh_token": login["refresh_token"]})
    new_login = await client.post("/api/v1/auth/login", json={"identifier": "known@example.com", "password": _NEW_PASSWORD})

    assert confirm.status_code == HTTPStatus.NO_CONTENT
    assert (again.status_code, again.json()["error_code"]) == (HTTPStatus.BAD_REQUEST, "TOKEN_INVALID")
    assert old_refresh.json()["error_code"] == "REFRESH_INVALID"
    assert new_login.status_code == HTTPStatus.OK


async def test__password_reset__newer_request_supersedes_older_token(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, job_queue: InMemoryJobQueue
) -> None:
    await create_user(db_session, hasher, email="known@example.com")
    await client.post(f"{_RESET}/request", json={"email": "known@example.com"})
    first = await _token_from_queue(job_queue, JobName.SEND_PASSWORD_RESET)
    await client.post(f"{_RESET}/request", json={"email": "known@example.com"})

    response = await client.post(f"{_RESET}/confirm", json={"token": first, "new_password": _NEW_PASSWORD})

    assert response.json()["error_code"] == "TOKEN_INVALID"


async def test__password_reset__expired_token_and_weak_password(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, job_queue: InMemoryJobQueue, clock: FrozenClock
) -> None:
    await create_user(db_session, hasher, email="known@example.com")
    await client.post(f"{_RESET}/request", json={"email": "known@example.com"})
    token = await _token_from_queue(job_queue, JobName.SEND_PASSWORD_RESET)

    weak = await client.post(f"{_RESET}/confirm", json={"token": token, "new_password": "password1234"})
    clock.advance(timedelta(hours=1))
    expired = await client.post(f"{_RESET}/confirm", json={"token": token, "new_password": _NEW_PASSWORD})

    assert (weak.status_code, weak.json()["error_code"]) == (HTTPStatus.UNPROCESSABLE_ENTITY, "WEAK_PASSWORD")
    assert "password1234" not in weak.text
    assert expired.json()["error_code"] == "TOKEN_INVALID"  # the weak attempt did not burn the token; time did


async def test__password_reset__request_is_limited_to_five_per_hour_per_email(client: AsyncClient) -> None:
    statuses = [
        (await client.post(f"{_RESET}/request", json={"email": "ghost@example.com"})).status_code for _ in range(6)
    ]

    assert statuses == [HTTPStatus.ACCEPTED] * 5 + [HTTPStatus.TOO_MANY_REQUESTS]


async def test__verify_email__flow_resend_and_confirm(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, job_queue: InMemoryJobQueue
) -> None:
    await create_user(db_session, hasher, email="player@example.com")
    login = (await client.post("/api/v1/auth/login", json={"identifier": "player@example.com", "password": STRONG_PASSWORD})).json()

    resend = await client.post("/api/v1/auth/verify-email/resend", headers=bearer(login["access_token"]))
    token = await _token_from_queue(job_queue, JobName.SEND_VERIFICATION_EMAIL)
    verify = await client.post("/api/v1/auth/verify-email", json={"token": token})
    reuse = await client.post("/api/v1/auth/verify-email", json={"token": token})
    resend_verified = await client.post("/api/v1/auth/verify-email/resend", headers=bearer(login["access_token"]))
    me_state = await client.post("/api/v1/auth/login", json={"identifier": "player@example.com", "password": STRONG_PASSWORD})

    assert (resend.status_code, resend.json()) == (HTTPStatus.ACCEPTED, {"status": "accepted"})
    assert verify.status_code == HTTPStatus.NO_CONTENT
    assert reuse.json()["error_code"] == "TOKEN_INVALID"
    assert resend_verified.status_code == HTTPStatus.ACCEPTED
    assert len(job_queue.sent) == 1  # already verified: nothing sent
    assert me_state.json()["user"]["email_verified"] is True


async def test__verify_resend__is_limited_to_three_per_hour_per_user(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    await create_user(db_session, hasher, email="player@example.com")
    login = (await client.post("/api/v1/auth/login", json={"identifier": "player@example.com", "password": STRONG_PASSWORD})).json()

    statuses = [
        (await client.post("/api/v1/auth/verify-email/resend", headers=bearer(login["access_token"]))).status_code
        for _ in range(4)
    ]

    assert statuses == [HTTPStatus.ACCEPTED] * 3 + [HTTPStatus.TOO_MANY_REQUESTS]


async def test__setup__activates_pending_trainer_and_returns_tokens(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, clock: FrozenClock
) -> None:
    trainer = await create_user(
        db_session, hasher, email="coach-t@example.com", role=Role.TRAINER,
        status=UserStatus.PENDING, must_change_password=True,
    )
    raw = "setup-token-" + "x" * 32
    from src.core.security import hash_token

    async with db_session.begin():
        db_session.add(OneTimeToken(
            id=uuid7(), user_id=trainer.id, purpose=_purpose("trainer_setup"), token_hash=hash_token(raw),
            expires_at=clock.now() + timedelta(hours=24),
        ))

    response = await client.post("/api/v1/auth/setup", json={"token": raw, "new_password": _NEW_PASSWORD})

    body = response.json()
    assert response.status_code == HTTPStatus.OK
    assert body["user"] == {
        "id": str(trainer.id), "email": "coach-t@example.com", "role": "trainer", "status": "active",
        "email_verified": True, "must_change_password": False,
    }
    assert body["trainer_id"] == str(trainer.id)
    audit = await read(db_session, lambda s: s.scalars(select(AuditLog.action)))
    assert list(audit) == ["trainer.setup_completed"]


def _purpose(value: str):  # noqa: ANN202
    from src.models.enums import OneTimeTokenPurpose

    return OneTimeTokenPurpose(value)
```

(Tidy the inline imports into the module header; they are inline only to keep the snippet short.)

**Step 2: Run:** `uv run pytest tests/e2e/test_auth_token_routes.py` — Expected: FAIL (404 on the new routes).

**Step 3: Implement**

Add to `AuthService` (constructor gains `otts: OneTimeTokenRepository` and `audit: AuditService`; update `build_auth_service` accordingly):

```python
# additions to src/services/auth.py
from uuid import uuid7

from src.core.ports import JobName
from src.core.rate_limit import PASSWORD_RESET_PER_EMAIL, VERIFY_RESEND_PER_USER
from src.models.enums import OneTimeTokenPurpose
from src.models.identity import OneTimeToken
from src.core.security import generate_opaque_token


    async def request_password_reset(self, email: str) -> None:
        """Always succeeds from the caller's view (no enumeration). Decision A10: unknown emails skip two INSERTs."""
        await self._limiter.hit(PASSWORD_RESET_PER_EMAIL, email)
        async with self._uow.begin():
            user = await self._users.find_by_email(email)
            if user is None or user.status is not UserStatus.ACTIVE:
                return
            await self._issue_token(
                user, OneTimeTokenPurpose.PASSWORD_RESET, self._settings.password_reset_ttl_minutes * 60,
                JobName.SEND_PASSWORD_RESET,
            )

    async def confirm_password_reset(self, token: str, new_password: str) -> None:
        await self._hasher.validate_policy(new_password)
        new_hash = await self._hasher.hash(new_password)  # CPU work before the transaction
        async with self._uow.begin():
            now = self._clock.now()
            ott = await self._otts.consume(hash_token(token), OneTimeTokenPurpose.PASSWORD_RESET, now)
            user = await self._users.get_for_update(ott.user_id) if ott else None
            if ott is None or user is None:
                raise _token_invalid()
            user.password_hash = new_hash
            user.must_change_password = False
            await self._refresh_tokens.revoke_user_families(user.id, now)
            self._audit.record("user.password_reset", actor_user_id=user.id, target_type="user", target_id=user.id)
        await self._cache.invalidate(user.id)

    async def verify_email(self, token: str) -> None:
        async with self._uow.begin():
            ott = await self._otts.consume(hash_token(token), OneTimeTokenPurpose.EMAIL_VERIFY, self._clock.now())
            user = await self._users.get_for_update(ott.user_id) if ott else None
            if ott is None or user is None:
                raise _token_invalid()
            user.is_email_verified = True
        await self._cache.invalidate(user.id)

    async def resend_verification(self, user_id: UUID) -> None:
        await self._limiter.hit(VERIFY_RESEND_PER_USER, str(user_id))
        async with self._uow.begin():
            user = await self._users.get_by_id(user_id)
            if user is None or user.is_email_verified:
                return  # already verified: still 202, nothing sent
            await self._issue_token(
                user, OneTimeTokenPurpose.EMAIL_VERIFY, self._settings.email_verify_ttl_hours * 3600,
                JobName.SEND_VERIFICATION_EMAIL,
            )

    async def setup(self, token: str, new_password: str, ctx: RequestContext) -> AuthResult:
        await self._hasher.validate_policy(new_password)
        new_hash = await self._hasher.hash(new_password)
        async with self._uow.begin():
            now = self._clock.now()
            ott = await self._otts.consume(hash_token(token), OneTimeTokenPurpose.TRAINER_SETUP, now)
            user = await self._users.get_for_update(ott.user_id) if ott else None
            if ott is None or user is None or user.status not in (UserStatus.PENDING, UserStatus.ACTIVE):
                raise _token_invalid()
            user.password_hash = new_hash
            user.is_email_verified = True
            user.must_change_password = False
            user.status = UserStatus.ACTIVE
            trainer_id = await self._tenancy.default_trainer_id(user)
            tokens = await self._sessions.issue_pair(user, trainer_id=trainer_id, ctx=ctx)
            self._audit.record(
                "trainer.setup_completed", actor_user_id=user.id, target_type="user", target_id=user.id, ctx=ctx
            )
        await self._cache.invalidate(user.id)
        return AuthResult(user, tokens)

    async def _issue_token(
        self, user: User, purpose: OneTimeTokenPurpose, ttl_seconds: int, job: JobName
    ) -> None:
        now = self._clock.now()
        raw = generate_opaque_token()
        ott_id = uuid7()
        await self._otts.supersede_open(user.id, purpose, now)
        self._otts.add(OneTimeToken(
            id=ott_id, user_id=user.id, purpose=purpose, token_hash=hash_token(raw),
            expires_at=now + timedelta(seconds=ttl_seconds),
        ))
        # Decision A2: the raw token travels as a job argument; the job resolves the recipient by ott_id.
        self._queue.enqueue_after_commit(job, job_id=f"{job.value}:{ott_id}", ott_id=str(ott_id), token=raw)


def _token_invalid() -> DomainError:
    return DomainError(ErrorCode.TOKEN_INVALID, "Token is invalid or expired.")
```

Fix while integrating: `request_password_reset` must `await self._issue_token(...)` (the draft above shows a sync call by mistake); `AuthService.__init__` also takes `queue: JobQueue`, `otts`, `audit`; import `timedelta`. Place `_issue_token` and `_token_invalid` after the public methods (private helpers last).

Routes (append to `src/api/v1/auth/routes.py`):

```python
from src.api.v1.auth.schemas import (
    AcceptedResponse, PasswordResetConfirm, PasswordResetRequest, SetupRequest, VerifyEmailRequest,
)

_ACCEPTED = AcceptedResponse()


@router.post(
    "/password-reset/request", status_code=HTTPStatus.ACCEPTED, response_model=AcceptedResponse,
    summary="Request a password reset", operation_id="auth_password_reset_request",
    responses=error_responses(ErrorCode.RATE_LIMITED, ErrorCode.VALIDATION_ERROR),
)
async def password_reset_request(body: PasswordResetRequest, service: _AuthServiceDep) -> AcceptedResponse:
    await service.request_password_reset(str(body.email))
    return _ACCEPTED


@router.post(
    "/password-reset/confirm", status_code=HTTPStatus.NO_CONTENT, response_class=Response,
    summary="Confirm a password reset", operation_id="auth_password_reset_confirm",
    dependencies=[Depends(ip_rate_limit)],
    responses=error_responses(ErrorCode.TOKEN_INVALID, ErrorCode.WEAK_PASSWORD, ErrorCode.RATE_LIMITED),
)
async def password_reset_confirm(body: PasswordResetConfirm, service: _AuthServiceDep) -> Response:
    await service.confirm_password_reset(body.token, body.new_password)
    return Response(status_code=HTTPStatus.NO_CONTENT)


@router.post(
    "/verify-email", status_code=HTTPStatus.NO_CONTENT, response_class=Response, summary="Verify email",
    operation_id="auth_verify_email", dependencies=[Depends(ip_rate_limit)],
    responses=error_responses(ErrorCode.TOKEN_INVALID, ErrorCode.RATE_LIMITED),
)
async def verify_email(body: VerifyEmailRequest, service: _AuthServiceDep) -> Response:
    await service.verify_email(body.token)
    return Response(status_code=HTTPStatus.NO_CONTENT)


@router.post(
    "/verify-email/resend", status_code=HTTPStatus.ACCEPTED, response_model=AcceptedResponse,
    summary="Resend the verification email", operation_id="auth_verify_email_resend",
    responses=error_responses(ErrorCode.UNAUTHENTICATED, ErrorCode.RATE_LIMITED),
)
async def resend_verification(
    principal: Annotated[Principal, Depends(get_gated_principal)], service: _AuthServiceDep
) -> AcceptedResponse:
    await service.resend_verification(principal.user_id)
    return _ACCEPTED


@router.post(
    "/setup", response_model=AuthResponse, summary="Complete trainer setup", operation_id="auth_setup",
    dependencies=[Depends(ip_rate_limit)],
    responses=error_responses(ErrorCode.TOKEN_INVALID, ErrorCode.WEAK_PASSWORD, ErrorCode.RATE_LIMITED),
)
async def setup(body: SetupRequest, ctx: RequestContextDep, service: _AuthServiceDep) -> AuthResponse:
    result = await service.setup(body.token, body.new_password, ctx)
    return to_auth_response(result.user, result.tokens)
```

Note on `resend`: the spec lists it as "Bearer" without stating the forced-change exemption; the exempt list in Conventions is explicit (`POST /me/password`, `POST /auth/setup`, `POST /auth/logout`, `GET /me`), so resend uses the gated principal.

The 202 password-reset response is the same object for known and unknown emails.

**Step 4: Run:** `uv run pytest tests/e2e tests/integration && uv run mypy src tests` — Expected: PASS. Common failure: `consume` for an expired token returns `None` only when the `Clock` value passed is `>= expires_at`; the test advances exactly 1 h, which is the boundary (`expires_at > now` is false at equality).

**Step 5: Commit**

```bash
git add src tests
git commit -m "feat(auth): add password reset, email verification, resend and trainer setup" -m "Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

---

### Task 19: Profile service, `GET/PATCH /me`, `POST /me/password`

**Files:**
- Create: `src/services/profile.py`, `src/api/v1/me/schemas.py`, `src/api/v1/me/routes.py`
- Modify: `src/services/auth.py` (add `change_password`), `src/api/v1/router.py`, `src/api/deps.py` (add `get_profile_service`), `src/services/factory.py` (add `build_profile_service`)
- Test: `tests/e2e/test_me_routes.py`

`PATCH /me` rules: omitted field unchanged; explicit `null` clears `phone` and `school` only; `null` for `first_name`, `last_name`, `timezone` is a `422`; use `model_fields_set`, never `is None`. `GET /me` and `POST /me/password` are exempt from the forced-change gate; `PATCH /me` is gated.

**Step 1: Write the failing tests**

```python
# tests/e2e/test_me_routes.py
from http import HTTPStatus

from httpx import AsyncClient
from pytest import fixture, mark
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.security import PasswordHasher
from src.models.enums import Role
from tests.conftest import STRONG_PASSWORD
from tests.e2e.conftest import bearer
from tests.helpers import create_user

pytestmark = mark.integration

_ME = "/api/v1/me"
_NEW_PASSWORD = "another-strong-passphrase-77"


async def _login(client: AsyncClient, email: str, password: str = STRONG_PASSWORD) -> dict[str, str]:
    return (await client.post("/api/v1/auth/login", json={"identifier": email, "password": password})).json()


async def test__me__returns_user_and_profile(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    user = await create_user(db_session, hasher, email="player@example.com")
    login = await _login(client, "player@example.com")

    response = await client.get(_ME, headers=bearer(login["access_token"]))

    assert response.status_code == HTTPStatus.OK
    assert response.json() == {
        "user": {
            "id": str(user.id), "email": "player@example.com", "role": "player", "status": "active",
            "email_verified": False, "must_change_password": False,
        },
        "profile": {
            "first_name": "Test", "last_name": "User", "phone": None, "school": None,
            "timezone": "UTC", "avatar_url": None,
        },
        "trainer_id": None,
        "impersonated_by": None,
    }


async def test__me__requires_authentication(client: AsyncClient) -> None:
    assert (await client.get(_ME)).status_code == HTTPStatus.UNAUTHORIZED


async def test__me_patch__updates_present_fields_and_clears_explicit_nulls(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    await create_user(db_session, hasher, email="player@example.com")
    headers = bearer((await _login(client, "player@example.com"))["access_token"])
    await client.patch(_ME, json={"phone": "+375291112233", "school": "School 5", "first_name": "Ann"}, headers=headers)

    omitted = await client.patch(_ME, json={"timezone": "Europe/Minsk"}, headers=headers)
    cleared = await client.patch(_ME, json={"phone": None}, headers=headers)

    assert omitted.json()["profile"]["phone"] == "+375291112233"  # omitted field unchanged
    assert omitted.json()["profile"]["timezone"] == "Europe/Minsk"
    assert cleared.json()["profile"] == {
        "first_name": "Ann", "last_name": "User", "phone": None, "school": "School 5",
        "timezone": "Europe/Minsk", "avatar_url": None,
    }


async def test__me_patch__rejects_forbidden_fields_null_required_fields_and_bad_timezone(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    await create_user(db_session, hasher, email="player@example.com")
    headers = bearer((await _login(client, "player@example.com"))["access_token"])

    responses = [
        await client.patch(_ME, json=body, headers=headers)
        for body in ({"role": "super_admin"}, {"email": "x@example.com"}, {"first_name": None}, {"timezone": "Mars/Base"})
    ]

    assert [response.status_code for response in responses] == [HTTPStatus.UNPROCESSABLE_ENTITY] * 4


async def test__me_patch__is_blocked_while_password_change_is_required(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    await create_user(db_session, hasher, email="t@example.com", role=Role.TRAINER, must_change_password=True)
    headers = bearer((await _login(client, "t@example.com"))["access_token"])

    patch = await client.patch(_ME, json={"school": "x"}, headers=headers)
    read = await client.get(_ME, headers=headers)

    assert (patch.status_code, patch.json()["error_code"]) == (HTTPStatus.FORBIDDEN, "PASSWORD_CHANGE_REQUIRED")
    assert read.status_code == HTTPStatus.OK


async def test__me_password__changes_password_clears_flag_and_keeps_callers_session(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    await create_user(db_session, hasher, email="t@example.com", role=Role.TRAINER, must_change_password=True)
    this_session = await _login(client, "t@example.com")
    other_session = await _login(client, "t@example.com")
    headers = bearer(this_session["access_token"])

    response = await client.post(
        f"{_ME}/password", json={"current_password": STRONG_PASSWORD, "new_password": _NEW_PASSWORD}, headers=headers
    )
    kept = await client.post("/api/v1/auth/refresh", json={"refresh_token": this_session["refresh_token"]})
    dropped = await client.post("/api/v1/auth/refresh", json={"refresh_token": other_session["refresh_token"]})
    gated_now_open = await client.patch(_ME, json={"school": "x"}, headers=headers)
    relogin = await client.post("/api/v1/auth/login", json={"identifier": "t@example.com", "password": _NEW_PASSWORD})

    assert response.status_code == HTTPStatus.NO_CONTENT
    assert kept.status_code == HTTPStatus.OK
    assert dropped.json()["error_code"] == "REFRESH_INVALID"
    assert gated_now_open.status_code == HTTPStatus.OK  # cache was invalidated, flag cleared
    assert relogin.status_code == HTTPStatus.OK


async def test__me_password__wrong_current_password_and_weak_new_password(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    await create_user(db_session, hasher, email="player@example.com")
    headers = bearer((await _login(client, "player@example.com"))["access_token"])

    wrong = await client.post(f"{_ME}/password", json={"current_password": "nope-nope-nope-1", "new_password": _NEW_PASSWORD}, headers=headers)
    weak = await client.post(f"{_ME}/password", json={"current_password": STRONG_PASSWORD, "new_password": "password1234"}, headers=headers)

    assert (wrong.status_code, wrong.json()["error_code"]) == (HTTPStatus.UNAUTHORIZED, "INVALID_CREDENTIALS")
    assert (weak.status_code, weak.json()["error_code"]) == (HTTPStatus.UNPROCESSABLE_ENTITY, "WEAK_PASSWORD")


async def test__me_password__wrong_current_password_counts_toward_five_per_minute(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    await create_user(db_session, hasher, email="player@example.com")
    headers = bearer((await _login(client, "player@example.com"))["access_token"])
    body = {"current_password": "nope-nope-nope-1", "new_password": _NEW_PASSWORD}

    statuses = [(await client.post(f"{_ME}/password", json=body, headers=headers)).status_code for _ in range(6)]

    assert statuses == [HTTPStatus.UNAUTHORIZED] * 5 + [HTTPStatus.TOO_MANY_REQUESTS]
```

(Remove the unused `fixture` import when tidying.)

**Step 2: Run:** `uv run pytest tests/e2e/test_me_routes.py` — Expected: FAIL (404).

**Step 3: Implement**

```python
# src/api/v1/me/schemas.py
from typing import Self
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, Field, field_validator, model_validator

from src.api.v1.auth.schemas import UserBrief
from src.api.v1.common.schemas import Password, StrictRequest, Timezone

_NOT_NULLABLE = ("first_name", "last_name", "timezone")


class ProfileResponse(BaseModel):
    first_name: str
    last_name: str
    phone: str | None
    school: str | None
    timezone: Timezone
    avatar_url: str | None  # P1 always null; presigned URL derivation arrives with the avatar flow in P2


class MeResponse(BaseModel):
    user: UserBrief
    profile: ProfileResponse
    trainer_id: UUID | None
    impersonated_by: UUID | None


class UpdateMe(StrictRequest):
    first_name: str | None = Field(default=None, min_length=1, max_length=100)
    last_name: str | None = Field(default=None, min_length=1, max_length=100)
    phone: str | None = Field(default=None, max_length=32)
    school: str | None = Field(default=None, max_length=255)
    timezone: Timezone | None = None

    @field_validator("timezone")
    @classmethod
    def _known_timezone(cls, value: str | None) -> str | None:
        if value is None:
            return None
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError("unknown IANA timezone") from exc
        return value

    @model_validator(mode="after")
    def _required_fields_cannot_be_null(self) -> Self:
        for name in _NOT_NULLABLE:
            if name in self.model_fields_set and getattr(self, name) is None:
                raise ValueError(f"{name} cannot be null")
        return self


class ChangePasswordRequest(StrictRequest):
    current_password: str = Field(min_length=1, max_length=128)
    new_password: Password
```

```python
# src/services/profile.py
from collections.abc import Mapping
from uuid import UUID

from src.core.errors import DomainError, ErrorCode
from src.db.session import UnitOfWork
from src.models.identity import Profile, User
from src.repositories.users import UserRepository

_EDITABLE = frozenset({"first_name", "last_name", "phone", "school", "timezone"})


class ProfileService:
    def __init__(self, *, uow: UnitOfWork, users: UserRepository) -> None:
        self._uow = uow
        self._users = users

    async def get_me(self, user_id: UUID) -> tuple[User, Profile]:
        async with self._uow.begin():
            return await self._load(user_id)

    async def update_me(self, user_id: UUID, changes: Mapping[str, str | None]) -> tuple[User, Profile]:
        """`changes` holds only fields the client sent (model_dump(exclude_unset=True))."""
        async with self._uow.begin():
            user, profile = await self._load(user_id)
            for name, new_value in changes.items():
                if name in _EDITABLE:
                    setattr(profile, name, new_value)
            return user, profile

    async def _load(self, user_id: UUID) -> tuple[User, Profile]:
        user = await self._users.get_by_id(user_id)
        profile = await self._users.get_profile(user_id)
        if user is None or profile is None:
            raise DomainError(ErrorCode.NOT_FOUND, "Profile not found.")
        return user, profile
```

Add to `AuthService`:

```python
    async def change_password(
        self, *, user_id: UUID, family_id: UUID, current_password: str, new_password: str
    ) -> None:
        await self._limiter.hit(LOGIN_PER_USER, str(user_id))  # wrong guesses count toward 5/min
        async with self._uow.begin():
            user = await self._users.get_by_id(user_id)
        if user is None or not await self._hasher.verify(user.password_hash, current_password):
            raise DomainError(ErrorCode.INVALID_CREDENTIALS, "Invalid credentials.")
        await self._hasher.validate_policy(new_password, user_inputs=[user.email])
        new_hash = await self._hasher.hash(new_password)
        async with self._uow.begin():
            locked = await self._users.get_for_update(user_id)
            if locked is None:
                raise DomainError(ErrorCode.NOT_FOUND, "User not found.")
            locked.password_hash = new_hash
            locked.must_change_password = False
            await self._refresh_tokens.revoke_user_families(user_id, self._clock.now(), except_family_id=family_id)
            self._audit.record("user.password_changed", actor_user_id=user_id, target_type="user", target_id=user_id)
        await self._cache.invalidate(user_id)
```

(import `LOGIN_PER_USER`.) Routes:

```python
# src/api/v1/me/routes.py
from http import HTTPStatus
from typing import Annotated

from fastapi import APIRouter, Depends, Response

from src.api.deps import Principal, get_auth_service, get_gated_principal, get_principal, get_profile_service
from src.api.v1.auth.schemas import to_user_brief
from src.api.v1.common.responses import error_responses
from src.api.v1.me.schemas import ChangePasswordRequest, MeResponse, ProfileResponse, UpdateMe
from src.core.errors import ErrorCode
from src.models.identity import Profile, User
from src.services.auth import AuthService
from src.services.profile import ProfileService

router = APIRouter(prefix="/me", tags=["me"])

_ProfileServiceDep = Annotated[ProfileService, Depends(get_profile_service)]


@router.get(
    "", response_model=MeResponse, summary="Current user", operation_id="me_get",
    responses=error_responses(ErrorCode.UNAUTHENTICATED),
)
async def get_me(
    principal: Annotated[Principal, Depends(get_principal)], service: _ProfileServiceDep
) -> MeResponse:
    user, profile = await service.get_me(principal.user_id)
    return _to_me(user, profile, principal)


@router.patch(
    "", response_model=MeResponse, summary="Update own profile", operation_id="me_update",
    responses=error_responses(ErrorCode.UNAUTHENTICATED, ErrorCode.PASSWORD_CHANGE_REQUIRED, ErrorCode.VALIDATION_ERROR),
)
async def update_me(
    body: UpdateMe, principal: Annotated[Principal, Depends(get_gated_principal)], service: _ProfileServiceDep
) -> MeResponse:
    user, profile = await service.update_me(principal.user_id, body.model_dump(exclude_unset=True))
    return _to_me(user, profile, principal)


@router.post(
    "/password", status_code=HTTPStatus.NO_CONTENT, response_class=Response, summary="Change password",
    operation_id="me_change_password",
    responses=error_responses(ErrorCode.INVALID_CREDENTIALS, ErrorCode.WEAK_PASSWORD, ErrorCode.RATE_LIMITED),
)
async def change_password(
    body: ChangePasswordRequest, principal: Annotated[Principal, Depends(get_principal)],
    service: Annotated[AuthService, Depends(get_auth_service)],
) -> Response:
    await service.change_password(
        user_id=principal.user_id, family_id=principal.family_id,
        current_password=body.current_password, new_password=body.new_password,
    )
    return Response(status_code=HTTPStatus.NO_CONTENT)


def _to_me(user: User, profile: Profile, principal: Principal) -> MeResponse:
    return MeResponse(
        user=to_user_brief(user),
        profile=ProfileResponse(
            first_name=profile.first_name, last_name=profile.last_name, phone=profile.phone,
            school=profile.school, timezone=profile.timezone, avatar_url=None,
        ),
        trainer_id=principal.trainer_id, impersonated_by=principal.act,
    )
```

Wire the router in `src/api/v1/router.py` (`api_router.include_router(me_router)`), add `get_profile_service` to `deps.py` using `ProfileService(uow=UnitOfWork(session, queue), users=UserRepository(session))` (via a `build_profile_service` function in `factory.py`).

`PATCH /me` through `MeResponse.profile.timezone`: the `Timezone` annotation only constrains length; the validator on `UpdateMe` is what rejects unknown zones.

**Step 4: Run:** `uv run pytest && uv run ruff check . && uv run ruff format --check . && uv run mypy src tests` — Expected: PASS. If `PATCH /me` with `{"timezone": null}` is accepted, `model_fields_set` handling is wrong; the validator order matters (`mode="after"`).

**Step 5: Commit**

```bash
git add src tests
git commit -m "feat(me): add GET/PATCH /me and POST /me/password with forced-change handling" -m "Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

---

### Task 20: Email jobs, ARQ adapter and worker

**Files:**
- Create: `src/integrations/arq_queue.py`, `src/integrations/console_email.py`, `src/jobs/identity_jobs.py`, `src/jobs/worker.py`
- Test: `tests/integration/test_identity_jobs.py`, `tests/unit/test_arq_queue.py`

Jobs take `ott_id` and `token`, resolve the recipient from the DB, and send a link built from `FRONTEND_BASE_URL`. A job is idempotent: if the token row is already used or expired it does nothing. Retry policy (BR-015): up to 5 tries with exponential backoff, then a `job.dead_letter` log record and no exception.

**Step 1: Write the failing tests**

```python
# tests/unit/test_arq_queue.py
from pytest import mark
from pytest_mock import MockerFixture

from src.core.ports import JobName
from src.integrations.arq_queue import ArqJobQueue


async def test__arq_queue__flush_enqueues_buffered_jobs_with_deterministic_ids(mocker: MockerFixture) -> None:
    pool = mocker.AsyncMock()
    queue = ArqJobQueue(pool)
    queue.enqueue_after_commit(JobName.SEND_PASSWORD_RESET, job_id="send_password_reset:1", ott_id="1", token="t")

    pool.enqueue_job.assert_not_called()
    await queue.flush()

    pool.enqueue_job.assert_awaited_once_with(
        "send_password_reset", _job_id="send_password_reset:1", ott_id="1", token="t"
    )


async def test__arq_queue__discard_drops_buffer(mocker: MockerFixture) -> None:
    pool = mocker.AsyncMock()
    queue = ArqJobQueue(pool)
    queue.enqueue_after_commit(JobName.SEND_PASSWORD_RESET, job_id="j", ott_id="1", token="t")

    queue.discard()
    await queue.flush()

    pool.enqueue_job.assert_not_called()


async def test__arq_queue__redis_failure_after_commit_is_logged_not_raised(mocker: MockerFixture) -> None:
    from redis.exceptions import ConnectionError as RedisConnectionError

    pool = mocker.AsyncMock()
    pool.enqueue_job.side_effect = RedisConnectionError("down")
    queue = ArqJobQueue(pool)
    queue.enqueue_after_commit(JobName.SEND_PASSWORD_RESET, job_id="j", ott_id="1", token="t")

    await queue.flush()  # accepted gap (architect section 4): the user can re-trigger the email
```

```python
# tests/integration/test_identity_jobs.py
from datetime import timedelta
from uuid import uuid7

from pytest import mark, raises
from sqlalchemy.ext.asyncio import AsyncSession, AsyncEngine, async_sessionmaker
from arq import Retry

from src.core.config import Settings
from src.core.ports import EmailTemplate
from src.core.security import PasswordHasher, hash_token
from src.jobs.identity_jobs import send_password_reset, send_verification_email
from src.models.enums import OneTimeTokenPurpose
from src.models.identity import OneTimeToken
from tests.fakes.clock import FrozenClock
from tests.fakes.email import RecordingEmailSender
from tests.helpers import create_user

pytestmark = mark.integration


def _ctx(session_factory: object, email: RecordingEmailSender, settings: Settings, clock: FrozenClock, try_number: int = 1) -> dict[str, object]:
    return {"session_factory": session_factory, "email_sender": email, "settings": settings, "clock": clock, "job_try": try_number}


async def _seed(db_session: AsyncSession, hasher: PasswordHasher, clock: FrozenClock, purpose: OneTimeTokenPurpose) -> tuple[str, str]:
    user = await create_user(db_session, hasher, email="player@example.com")
    ott_id = uuid7()
    async with db_session.begin():
        db_session.add(OneTimeToken(
            id=ott_id, user_id=user.id, purpose=purpose, token_hash=hash_token("raw-token"),
            expires_at=clock.now() + timedelta(hours=1),
        ))
    return str(ott_id), "player@example.com"


async def test__send_password_reset__sends_link_to_the_users_address(
    db_session: AsyncSession, settings: Settings, clock: FrozenClock, hasher: PasswordHasher, session_factory_for_jobs: object
) -> None:
    ott_id, email = await _seed(db_session, hasher, clock, OneTimeTokenPurpose.PASSWORD_RESET)
    sender = RecordingEmailSender()

    await send_password_reset(_ctx(session_factory_for_jobs, sender, settings, clock), ott_id=ott_id, token="raw-token")

    assert [(sent.to, sent.template, sent.link) for sent in sender.sent] == [
        (email, EmailTemplate.PASSWORD_RESET, "http://localhost:3000/reset-password?token=raw-token")
    ]


async def test__send_verification_email__skips_used_or_expired_tokens(
    db_session: AsyncSession, settings: Settings, clock: FrozenClock, hasher: PasswordHasher, session_factory_for_jobs: object
) -> None:
    ott_id, _ = await _seed(db_session, hasher, clock, OneTimeTokenPurpose.EMAIL_VERIFY)
    sender = RecordingEmailSender()
    clock.advance(timedelta(hours=2))

    await send_verification_email(_ctx(session_factory_for_jobs, sender, settings, clock), ott_id=ott_id, token="raw-token")

    assert sender.sent == []


async def test__jobs__delivery_failure_retries_with_backoff_then_gives_up_quietly(
    db_session: AsyncSession, settings: Settings, clock: FrozenClock, hasher: PasswordHasher, session_factory_for_jobs: object
) -> None:
    ott_id, _ = await _seed(db_session, hasher, clock, OneTimeTokenPurpose.PASSWORD_RESET)
    failing = RecordingEmailSender(fail_times=10)

    with raises(Retry):
        await send_password_reset(_ctx(session_factory_for_jobs, failing, settings, clock, try_number=1), ott_id=ott_id, token="raw-token")
    await send_password_reset(_ctx(session_factory_for_jobs, failing, settings, clock, try_number=5), ott_id=ott_id, token="raw-token")
```

Add to `tests/integration/conftest.py` a `session_factory_for_jobs` fixture returning the same borrow-the-test-session factory used in `tests/e2e/conftest.py` (move that helper into `tests/helpers.py` as `borrow(session)` so both conftests share it).

**Step 2: Run:** `uv run pytest tests/unit/test_arq_queue.py tests/integration/test_identity_jobs.py` — Expected: FAIL `ModuleNotFoundError`.

**Step 3: Implement**

```python
# src/integrations/arq_queue.py
from dataclasses import dataclass

from arq.connections import ArqRedis
from redis.exceptions import RedisError
from structlog import get_logger

from src.core.ports import JobName

_logger = get_logger(__name__)


@dataclass(frozen=True)
class _PendingJob:
    job: JobName
    job_id: str
    kwargs: dict[str, str | int]


class ArqJobQueue:
    """Per-request buffer in front of ARQ. Only this module and src/jobs import `arq` (architect section 4)."""

    def __init__(self, pool: ArqRedis) -> None:
        self._pool = pool
        self._pending: list[_PendingJob] = []

    def enqueue_after_commit(self, job: JobName, *, job_id: str, **kwargs: str | int) -> None:
        self._pending.append(_PendingJob(job, job_id, dict(kwargs)))

    async def flush(self) -> None:
        pending, self._pending = self._pending, []
        for item in pending:
            try:
                await self._pool.enqueue_job(item.job.value, _job_id=item.job_id, **item.kwargs)
            except (RedisError, OSError):
                # Known gap: a crash or broker outage after commit loses the job. Users can re-trigger the email.
                _logger.error("job.enqueue_failed", job=item.job.value, job_id=item.job_id)

    def discard(self) -> None:
        self._pending.clear()
```

```python
# src/integrations/console_email.py
from structlog import get_logger

from src.core.config import Settings
from src.core.ports import EmailTemplate

_logger = get_logger(__name__)


class ConsoleEmailSender:
    """Development adapter (decision A8). The link is logged only when ENVIRONMENT=local; addresses never are."""

    def __init__(self, settings: Settings) -> None:
        self._log_links = settings.environment == "local"

    async def send(self, *, to: str, template: EmailTemplate, link: str) -> None:
        _logger.info("email.sent", template=template.value, link=link if self._log_links else None)
```

```python
# src/jobs/identity_jobs.py
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from arq import Retry
from structlog import get_logger

from src.core.config import Settings
from src.core.ports import Clock, EmailDeliveryError, EmailSender, EmailTemplate
from src.core.security import hash_token
from src.db.session import SessionFactory
from src.models.enums import OneTimeTokenPurpose
from src.repositories.one_time_tokens import OneTimeTokenRepository
from src.repositories.users import UserRepository

_logger = get_logger(__name__)
_MAX_TRIES = 5
_BACKOFF_BASE_SECONDS = 2


async def send_password_reset(ctx: Mapping[str, Any], *, ott_id: str, token: str) -> None:
    await _send(ctx, ott_id, token, OneTimeTokenPurpose.PASSWORD_RESET, EmailTemplate.PASSWORD_RESET, "reset-password")


async def send_verification_email(ctx: Mapping[str, Any], *, ott_id: str, token: str) -> None:
    await _send(ctx, ott_id, token, OneTimeTokenPurpose.EMAIL_VERIFY, EmailTemplate.EMAIL_VERIFICATION, "verify-email")


async def _send(
    ctx: Mapping[str, Any], ott_id: str, token: str, purpose: OneTimeTokenPurpose,
    template: EmailTemplate, path: str,
) -> None:
    settings: Settings = ctx["settings"]
    clock: Clock = ctx["clock"]
    sender: EmailSender = ctx["email_sender"]
    session_factory: SessionFactory = ctx["session_factory"]
    recipient: str | None = None
    async with session_factory() as session:
        async with session.begin():
            row = await OneTimeTokenRepository(session).get_by_id(_parse_uuid(ott_id))
            # Idempotency guard: only an open, unexpired token of the expected purpose gets mail.
            if (
                row is not None and row.purpose is purpose and row.used_at is None
                and row.expires_at > clock.now() and row.token_hash == hash_token(token)
            ):
                user = await UserRepository(session).get_by_id(row.user_id)
                recipient = user.email if user is not None else None
    if recipient is None:
        _logger.info("job.skipped", ott_id=ott_id)
        return
    try:
        await sender.send(to=recipient, template=template, link=f"{settings.frontend_base_url}/{path}?token={token}")
    except EmailDeliveryError as exc:
        await _retry_or_give_up(ctx, ott_id, exc)


async def _retry_or_give_up(ctx: Mapping[str, Any], ott_id: str, exc: EmailDeliveryError) -> None:
    attempt = int(ctx.get("job_try", 1))
    if attempt >= _MAX_TRIES:
        _logger.error("job.dead_letter", ott_id=ott_id, attempts=attempt)
        return
    raise Retry(defer=_BACKOFF_BASE_SECONDS**attempt) from exc


def _parse_uuid(value: str):  # noqa: ANN202
    from uuid import UUID

    return UUID(value)
```

(Tidy: import `UUID` in the header, annotate `-> UUID`; unused imports `Awaitable`, `Callable` go away.)

```python
# src/jobs/worker.py  (entry point: arq src.jobs.worker.WorkerSettings; excluded from coverage)
from collections.abc import Mapping
from typing import Any

from arq.connections import RedisSettings

from src.core.clock import SystemClock
from src.core.config import get_settings
from src.core.logging import configure_logging
from src.db.session import create_engine, create_session_factory
from src.integrations.console_email import ConsoleEmailSender
from src.jobs.identity_jobs import send_password_reset, send_verification_email


async def on_startup(ctx: dict[str, Any]) -> None:
    settings = get_settings()
    configure_logging()
    engine = create_engine(settings.database_url)
    ctx.update(
        settings=settings, clock=SystemClock(), engine=engine,
        session_factory=create_session_factory(engine), email_sender=ConsoleEmailSender(settings),
    )


async def on_shutdown(ctx: Mapping[str, Any]) -> None:
    await ctx["engine"].dispose()


class WorkerSettings:
    functions = [send_password_reset, send_verification_email]
    on_startup = on_startup
    on_shutdown = on_shutdown
    redis_settings = RedisSettings.from_dsn(get_settings().redis_url)
    max_tries = 5
    keep_result = 0  # decision A2: job arguments (raw one-time tokens) are not retained after completion
```

**Step 4: Run:** `uv run pytest && uv run ruff check . && uv run ruff format --check . && uv run mypy src tests` — Expected: PASS.

**Step 5: Commit**

```bash
git add src tests
git commit -m "feat(jobs): add ARQ queue adapter, console email sender and P1 email jobs" -m "Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

---

### Task 21: Spec and upstream-document cleanup (no Markdown tests)

**Files:**
- Modify: `specs/api-designer-spec.md`, `specs/architect-architecture.md`, `specs/MANIFEST.md`
- Modify: `tasks/TASK-001/requirements-analyst-requirements.md`, `tasks/TASK-001/brainstorm-design.md`

Documentation changes are verified by the grep commands in each step, not by pytest. Edit with the `Edit` tool; read each file first. Dates use `2026-12-14`.

**Step 1: `specs/api-designer-spec.md`**

1. Conventions table, row `Auth`: after "pinned alg, `kid`" add "; claims `sub, role, trainer_id, fid, act?, jti` (`fid` = refresh family id, used by `POST /me/password`)".
2. Conventions table, row `Rate limit`: replace "all other routes 300/min per principal" with "all other routes 300/min per principal (per IP on unauthenticated routes)".
3. Section `PATCH /me`: replace the sentence "Fields omitted are unchanged; explicit `null` clears `phone` and `school` only." with:
   "Omitted fields are unchanged. Explicit `null` clears `phone` and `school`; `null` for `first_name`, `last_name` or `timezone` returns `422 VALIDATION_ERROR`. Implementation rule: distinguish omitted from `null` with `model_fields_set`, never `is None`. Test obligation: PATCH `{"phone": null}` clears it, PATCH `{}` changes nothing."
4. Section `POST /auth/verify-email/resend`: add "Under forced password change this route returns `403 PASSWORD_CHANGE_REQUIRED` (it is not in the exempt list)."
5. Replace the whole `## Open Items` section with:

```markdown
## Open Items

- Conv §5 and spec §9 were not available in the repository. `ErrorCode` in `src/core/errors.py` is the executable source of the catalogue above (39 codes). Reconcile with spec §9 when the source document is available.
- `POST /me/players/{id}/login` is listed in P4 by phase, but the Players CRUD it depends on is P2. Kept in P4; revisit when planning P2.
```

Verify:

```bash
grep -c "model_fields_set" specs/api-designer-spec.md            # expect 1
grep -n "G-16" specs/api-designer-spec.md                         # expect no output
grep -n "claims \`sub, role, trainer_id, fid" specs/api-designer-spec.md   # expect 1 line
```

**Step 2: `specs/architect-architecture.md`**

Append to the TASK-001 section (before the checklists) a short subsection, and amend two places:

- Section 4 (jobs): add a bullet "**Token delivery (decision A2):** email jobs receive `ott_id` and the raw one-time `token` as arguments and look up the recipient by `ott_id`. ARQ `keep_result=0`; `token` is redacted in logs. Upgrade path if Redis retention is unacceptable: an encrypted `delivery_ciphertext` column on `one_time_tokens`, nulled after send."
- Section 1 (tenant switching): add "Principal cache layout: one Redis hash `principal:{user_id}` with one field per tenant context; `DEL` invalidates every context (same 30 s TTL)."
- Section 5 (refresh): add "`refresh_tokens.successor_id` links the consumed row to its successor so the grace path can check the successor is still unconsumed and unrevoked. Access tokens carry the refresh family id as claim `fid`."
- Module placement table: change the Jobs row to `src/jobs/identity_jobs.py` (job functions) and `src/jobs/worker.py` (`WorkerSettings`).
- Open items handed forward: strike G-16 and the resend-invite item (both resolved: wheels checked, `POST /admin/users/{id}/resend-invite` exists in the API spec).

Verify:

```bash
grep -c "fid" specs/architect-architecture.md                     # expect >= 1
grep -n "G-16" specs/architect-architecture.md                    # expect no output, or only a "resolved" note
```

**Step 3: `tasks/TASK-001/requirements-analyst-requirements.md`**

- Endpoints table (lines ~198-213): replace the `me` row `GET/PATCH /me; PUT /me/avatar, POST /me/avatar/confirm; POST /me/email-change; GET /me/contexts` with the rows from the API spec, and add the endpoints the requirements omitted. Use this block (reference the spec instead of copying schemas):

```markdown
| auth | POST `/auth/switch-context`, `/auth/setup`, `/auth/email-change/confirm` | Context, trainer setup, email change | P1/P2 |
| me | GET/PATCH `/me`; POST `/me/password`, `/me/email-change`; POST `/me/avatar/upload-url`, `/me/avatar/confirm`; GET `/me/contexts` | Own profile | P1/P2 |
| me | GET/PATCH `/me/coach-profile`; POST `/me/players/{id}/login` | Coach profile, child login | P2/P4 |
| trainer | GET `/trainer/coaches`, `/trainer/coaches/{id}/availability`; POST `/trainer/coaches/{id}/deactivate` | Coach organisation (D-08) | P2 |
| trainer | POST `/trainer/branding/logo/upload-url`, `/trainer/branding/logo/confirm` | Logo upload | P4 |
| public | GET `/public/coaches/{id}` | Public coach profile | P2 |
| admin | POST `/admin/users/{id}/resend-invite` | Re-issue trainer invite | P3 |
```

  and add under the table: "Authoritative HTTP contract: `specs/api-designer-spec.md`."
- FR-061 text: change "`PUT /me/avatar` returns a presigned URL" to "`POST /me/avatar/upload-url` returns a presigned URL".
- Gap G-16: change `- [ ]` to `- [x]` and append "Resolved 2026-12-14: wheels resolve on 3.14 for fastapi, sqlalchemy, asyncpg, argon2-cffi, pyjwt, zxcvbn 4.5.0, cryptography, arq 0.28.0 (pins redis<6), alembic, structlog. `arq` is maintenance-only (#510), kept behind `JobQueue`."

Verify:

```bash
grep -n 'PUT `/me/avatar`' tasks/TASK-001/requirements-analyst-requirements.md   # expect no output
grep -c "/auth/switch-context" tasks/TASK-001/requirements-analyst-requirements.md   # expect >= 1
grep -n "G-16" tasks/TASK-001/requirements-analyst-requirements.md              # expect the [x] line
```

**Step 4: `tasks/TASK-001/brainstorm-design.md`**

The brainstorm still contradicts the architect ADR in three places. Edit them and add a pointer.

- D-01 row: change "re-issues the access token" to "re-issues the token pair (see ADR change in `specs/architect-architecture.md`)".
- D-09 / "Key flows - Refresh" / "Security - Refresh grace entry": replace "Redis" with "Postgres (`refresh_tokens.grace_ciphertext`, ADR change)" and drop "The Redis TTL is 5 s, so Redis never holds a usable plaintext token" (replace with "the 5 s limit is enforced at decrypt time").
- Open Questions: mark the G-16 bullet "Resolved 2026-12-14, see requirements G-16".
- Add as the first line under the title: `> Superseded where it conflicts with specs/architect-architecture.md (ADR changes: switch-context token pair, grace entry in Postgres).`

Verify:

```bash
grep -n -i "redis" tasks/TASK-001/brainstorm-design.md | grep -i -E "grace|successor"   # expect no output
grep -c "Superseded where it conflicts" tasks/TASK-001/brainstorm-design.md             # expect 1
```

**Step 5: `specs/MANIFEST.md`**

- Key Decisions: add "Access JWT carries `fid` (refresh family id); principal cache is one Redis hash per user; email jobs receive the raw one-time token as an argument (decision A2)".
- Specs Index "Last Updated" for both spec files: `2026-12-14 (TASK-001, P0-P1 plan)`.

**Step 6: Naming check (AGENTS.md file naming)**

Run: `ls tasks/TASK-001 specs`
Expected: only `brainstorm-design.md`, `requirements-analyst-requirements.md`, `writing-plans-plan.md` under `tasks/TASK-001`; `MANIFEST.md`, `README.md`, `api-designer-spec.md`, `architect-architecture.md` under `specs` (no unprefixed files).

**Step 7: Commit**

```bash
git add specs tasks
git commit -m "docs(specs): close API spec open items and align requirements and design with the ADR" -m "Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

---

### Task 22: README run notes and final verification (DoD, Standard tier)

**Files:**
- Modify: `README.md`

**Step 1: Add a short "Running" section to `README.md`**

Document: required environment variables (names only: `DATABASE_URL`, `REDIS_URL`, `JWT_SIGNING_KEY` >= 32 chars, `HASH_SALT` >= 16 chars, `ENVIRONMENT`, `FRONTEND_BASE_URL`, optional `APP_DB_ROLE`), and the commands:

```bash
uv run alembic upgrade head                          # APP_DB_ROLE=<DB_ROLE> to apply the audit_log grants
uv run uvicorn --factory src.main:create_app --proxy-headers
uv run arq src.jobs.worker.WorkerSettings
uv run pytest -m "not integration"                   # unit tests, no Docker
uv run pytest                                        # full suite, needs Docker
```

State the proxy caveat: client IP for rate limiting comes from `request.client`; behind a reverse proxy run uvicorn with `--proxy-headers` and set `FORWARDED_ALLOW_IPS` to the proxy address, otherwise every request shares one IP and the 10/min login limit locks everyone out.

**Step 2: Full gate with evidence (AGENTS.md: independent verification)**

```bash
uv run pytest --cov=src --cov-report=term-missing --cov-fail-under=85
uv run ruff check .
uv run ruff format --check .
uv run mypy src tests
git status --short
grep -rn "TODO\|FIXME\|HACK" src
```

Expected: all tests pass with coverage >= 85 % (NFR-008 gate; `src/api/lifespan.py` and `src/jobs/worker.py` are omitted in `pyproject.toml`); ruff and mypy clean; `git status` shows nothing untracked or modified that belongs to the task; the grep prints nothing. Paste the actual output into the Context Summary.

**Step 3: Manual smoke test (needs local Postgres and Redis)**

Start the two services with Docker (`docker run -d --name <DB_CONTAINER> -p 5432:5432 -e POSTGRES_PASSWORD=<DB_PASSWORD> postgres:16`, `docker run -d --name <REDIS_CONTAINER> -p 6379:6379 redis:7`), export the environment variables above in your shell (never in a committed file), then:

```bash
uv run alembic upgrade head
uv run uvicorn --factory src.main:create_app &
curl -s -o /dev/null -w "%{http_code}\n" localhost:8000/api/v1/openapi.json     # expect 200
curl -s -X POST localhost:8000/api/v1/auth/login -H 'Content-Type: application/json' \
  -d '{"identifier":"nobody@example.com","password":"x"}'                      # expect INVALID_CREDENTIALS envelope
```

Stop only the processes and containers you started (by PID / container name).

**Step 4: Run `/verify`** (Standard tier from `.claude/DOD.md`), then commit.

```bash
git add README.md
git commit -m "docs: add run instructions and finalise P0-P1 verification" -m "Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
```

---

## Risks and notes

- **Redis typing.** `redis-py` 5.3 type hints return `Awaitable[T] | T`; if `mypy --strict` rejects an `await`, narrow with a small typed wrapper in `src/core/` rather than sprinkling `# type: ignore`.
- **Argon2 test cost.** Tests use `time_cost=1, memory_cost_kib=8`; production defaults follow NFR-005 (3 passes, 64 MiB, 4 lanes). A benchmark against target hardware is an open NFR-005 item, not part of this plan.
- **Savepoint session rule.** Anything that touches `db_session` outside `session.begin()` autobegins a transaction and the next `begin()` raises `InvalidRequestError`. Use `tests.helpers.read()` for assertions.
- **Concurrency tests commit real rows.** They use `migrated_engine` directly and the `clean_committed_data` fixture truncates afterwards; do not run them against a shared database.
- **`principal` cache and role changes.** The principal's role comes from the DB/cache, not the token. A role change by an admin (P3) must call `PrincipalCache.invalidate`.
- **Unauthenticated per-IP limits and proxies.** See README note in Task 22.
- **What P2 must change in P1 code:** `TenantContextService` (real links), `AuthService.login` default context for players/coaches, `switch-context`, the `refresh_tokens.trainer_id` FK stays on `users(id)`.
