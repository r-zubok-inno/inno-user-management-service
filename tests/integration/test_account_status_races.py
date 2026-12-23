"""Writers that race an admin action or a password replacement on the same account."""

from asyncio import Event, create_task, gather, wait_for
from uuid import UUID, uuid4

from pytest import mark, param
from pytest_mock import MockerFixture
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from src.core.errors import DomainError, ErrorCode
from src.core.security import PasswordHasher
from src.models.audit import AuditLog
from src.models.identity import ImpersonationSession, RefreshToken, User
from src.services.factory import ServiceBuilder, ServiceDeps
from src.services.tenancy import TenantContextService
from tests.conftest import STRONG_PASSWORD
from tests.fakes.queue import InMemoryJobQueue
from tests.helpers import create_admin, create_user, interleave, make_ctx

pytestmark = mark.integration

_TIMEOUT_SECONDS = 5
_EMAIL = "raced.person@example.com"
_NEW_PASSWORD = "another-long-passphrase-for-testing-47"
_OTHER_PASSWORD = "a-third-long-passphrase-for-testing-58"
_ADMIN_ACTIONS = ["deactivate", "erase"]


async def test__impersonation_start__racing_deactivate_leaves_no_usable_session(
    migrated_engine: AsyncEngine,
    clean_committed_data: None,
    hasher: PasswordHasher,
    service_deps: ServiceDeps,
    job_queue: InMemoryJobQueue,
    mocker: MockerFixture,
) -> None:
    admin, target = await _admin_and_target(migrated_engine, hasher)
    reached, release = Event(), Event()
    original = TenantContextService.default_trainer_id

    async def _paused(service: TenantContextService, user: User) -> UUID | None:
        reached.set()
        await release.wait()
        return await original(service, user)

    mocker.patch.object(TenantContextService, "default_trainer_id", _paused)
    async with (
        AsyncSession(migrated_engine, expire_on_commit=False) as writer,
        AsyncSession(migrated_engine, expire_on_commit=False) as admin_session,
    ):
        start = (
            ServiceBuilder(session=writer, queue=job_queue, deps=service_deps)
            .impersonation()
            .start(admin_id=admin, target_id=target, reason="support", ctx=make_ctx())
        )
        deactivate = (
            ServiceBuilder(session=admin_session, queue=job_queue, deps=service_deps)
            .admin()
            .deactivate(admin_id=admin, user_id=target, reason=None, ctx=make_ctx())
        )
        await interleave(start, deactivate, reached=reached, release=release)

    async with AsyncSession(migrated_engine) as check:
        rows = (
            await check.execute(
                select(ImpersonationSession.end_reason, ImpersonationSession.ended_at).where(
                    ImpersonationSession.target_user_id == target
                )
            )
        ).all()

    assert [(reason, ended_at is not None) for reason, ended_at in rows] == [("deactivated", True)]
    assert await _live_token_count(migrated_engine, target) == 0


@mark.parametrize("action", [param(name, id=name) for name in _ADMIN_ACTIONS])
async def test__login__account_disabled_during_password_check_gets_no_tokens(
    action: str,
    migrated_engine: AsyncEngine,
    clean_committed_data: None,
    hasher: PasswordHasher,
    service_deps: ServiceDeps,
    job_queue: InMemoryJobQueue,
    mocker: MockerFixture,
) -> None:
    admin, target = await _admin_and_target(migrated_engine, hasher)
    reached, release = Event(), Event()
    original = PasswordHasher.verify

    async def _paused(self: PasswordHasher, password_hash: str, password: str) -> bool:
        reached.set()
        await release.wait()
        return await original(self, password_hash, password)

    mocker.patch.object(PasswordHasher, "verify", _paused)
    async with AsyncSession(migrated_engine, expire_on_commit=False) as writer:
        login = create_task(
            ServiceBuilder(session=writer, queue=job_queue, deps=service_deps)
            .auth()
            .login(_EMAIL, STRONG_PASSWORD, make_ctx())
        )
        await wait_for(reached.wait(), _TIMEOUT_SECONDS)
        await _disable(migrated_engine, service_deps, job_queue, action, admin, target)
        release.set()
        (outcome,) = await wait_for(gather(login, return_exceptions=True), _TIMEOUT_SECONDS)

    code = outcome.code if isinstance(outcome, DomainError) else None
    live_tokens = await _live_token_count(migrated_engine, target)
    assert (code, live_tokens) == (ErrorCode.INVALID_CREDENTIALS, 0)
    assert await _login_failure_reasons(migrated_engine, target) == ["inactive_account"]


@mark.parametrize("action", [param(name, id=name) for name in _ADMIN_ACTIONS])
async def test__change_password__account_disabled_during_hashing_keeps_the_password_hash(
    action: str,
    migrated_engine: AsyncEngine,
    clean_committed_data: None,
    hasher: PasswordHasher,
    service_deps: ServiceDeps,
    job_queue: InMemoryJobQueue,
    mocker: MockerFixture,
) -> None:
    admin, target = await _admin_and_target(migrated_engine, hasher)
    reached, release = Event(), Event()
    original = PasswordHasher.hash

    async def _paused(self: PasswordHasher, password: str) -> str:
        if password == _NEW_PASSWORD:  # erasure hashes too and must not be parked
            reached.set()
            await release.wait()
        return await original(self, password)

    mocker.patch.object(PasswordHasher, "hash", _paused)
    async with AsyncSession(migrated_engine, expire_on_commit=False) as writer:
        change = create_task(
            ServiceBuilder(session=writer, queue=job_queue, deps=service_deps)
            .auth()
            .change_password(
                user_id=target,
                family_id=uuid4(),
                current_password=STRONG_PASSWORD,
                new_password=_NEW_PASSWORD,
            )
        )
        await wait_for(reached.wait(), _TIMEOUT_SECONDS)
        await _disable(migrated_engine, service_deps, job_queue, action, admin, target)
        hash_after_admin_action = await _password_hash(migrated_engine, target)
        release.set()
        (outcome,) = await wait_for(gather(change, return_exceptions=True), _TIMEOUT_SECONDS)

    unchanged = await _password_hash(migrated_engine, target) == hash_after_admin_action
    assert (isinstance(outcome, DomainError), unchanged) == (True, True)


async def test__login__password_replaced_during_password_check_gets_no_tokens(
    migrated_engine: AsyncEngine,
    clean_committed_data: None,
    hasher: PasswordHasher,
    service_deps: ServiceDeps,
    job_queue: InMemoryJobQueue,
    mocker: MockerFixture,
) -> None:
    _, target = await _admin_and_target(migrated_engine, hasher)
    replacement_hash = await hasher.hash(_OTHER_PASSWORD)
    reached, release = Event(), Event()
    original = PasswordHasher.verify

    async def _paused(self: PasswordHasher, password_hash: str, password: str) -> bool:
        reached.set()
        await release.wait()
        return await original(self, password_hash, password)

    mocker.patch.object(PasswordHasher, "verify", _paused)
    async with AsyncSession(migrated_engine, expire_on_commit=False) as writer:
        login = create_task(
            ServiceBuilder(session=writer, queue=job_queue, deps=service_deps)
            .auth()
            .login(_EMAIL, STRONG_PASSWORD, make_ctx())
        )
        await wait_for(reached.wait(), _TIMEOUT_SECONDS)
        await _replace_password_hash(migrated_engine, target, replacement_hash)
        release.set()
        (outcome,) = await wait_for(gather(login, return_exceptions=True), _TIMEOUT_SECONDS)

    code = outcome.code if isinstance(outcome, DomainError) else None
    live_tokens = await _live_token_count(migrated_engine, target)
    assert (code, live_tokens) == (ErrorCode.INVALID_CREDENTIALS, 0)
    assert await _login_failure_reasons(migrated_engine, target) == ["bad_password"]


async def test__change_password__password_replaced_during_hashing_keeps_the_newer_hash(
    migrated_engine: AsyncEngine,
    clean_committed_data: None,
    hasher: PasswordHasher,
    service_deps: ServiceDeps,
    job_queue: InMemoryJobQueue,
    mocker: MockerFixture,
) -> None:
    _, target = await _admin_and_target(migrated_engine, hasher)
    replacement_hash = await hasher.hash(_OTHER_PASSWORD)
    reached, release = Event(), Event()
    original = PasswordHasher.hash

    async def _paused(self: PasswordHasher, password: str) -> str:
        reached.set()
        await release.wait()
        return await original(self, password)

    mocker.patch.object(PasswordHasher, "hash", _paused)
    async with AsyncSession(migrated_engine, expire_on_commit=False) as writer:
        change = create_task(
            ServiceBuilder(session=writer, queue=job_queue, deps=service_deps)
            .auth()
            .change_password(
                user_id=target,
                family_id=uuid4(),
                current_password=STRONG_PASSWORD,
                new_password=_NEW_PASSWORD,
            )
        )
        await wait_for(reached.wait(), _TIMEOUT_SECONDS)
        await _replace_password_hash(migrated_engine, target, replacement_hash)
        release.set()
        (outcome,) = await wait_for(gather(change, return_exceptions=True), _TIMEOUT_SECONDS)

    code = outcome.code if isinstance(outcome, DomainError) else None
    stored_hash = await _password_hash(migrated_engine, target)
    assert (code, stored_hash) == (ErrorCode.INVALID_CREDENTIALS, replacement_hash)


async def _admin_and_target(engine: AsyncEngine, hasher: PasswordHasher) -> tuple[UUID, UUID]:
    async with AsyncSession(engine, expire_on_commit=False) as setup:
        admin = await create_admin(setup, hasher)
        target = await create_user(setup, hasher, email=_EMAIL)
    return admin.id, target.id


async def _disable(
    engine: AsyncEngine,
    deps: ServiceDeps,
    queue: InMemoryJobQueue,
    action: str,
    admin_id: UUID,
    user_id: UUID,
) -> None:
    async with AsyncSession(engine, expire_on_commit=False) as session:
        service = ServiceBuilder(session=session, queue=queue, deps=deps).admin()
        operation = service.erase if action == "erase" else service.deactivate
        await operation(admin_id=admin_id, user_id=user_id, reason=None, ctx=make_ctx())


async def _replace_password_hash(engine: AsyncEngine, user_id: UUID, password_hash: str) -> None:
    async with AsyncSession(engine) as session, session.begin():
        await session.execute(
            update(User).where(User.id == user_id).values(password_hash=password_hash)
        )


async def _live_token_count(engine: AsyncEngine, user_id: UUID) -> int:
    async with AsyncSession(engine) as check:
        return (
            await check.execute(
                select(func.count())
                .select_from(RefreshToken)
                .where(RefreshToken.user_id == user_id, RefreshToken.revoked_at.is_(None))
            )
        ).scalar_one()


async def _login_failure_reasons(engine: AsyncEngine, user_id: UUID) -> list[str]:
    async with AsyncSession(engine) as check:
        rows = await check.execute(
            select(AuditLog.metadata_).where(
                AuditLog.action == "auth.login_failed", AuditLog.target_id == user_id
            )
        )
        return [str((metadata or {}).get("reason")) for metadata in rows.scalars()]


async def _password_hash(engine: AsyncEngine, user_id: UUID) -> str:
    async with AsyncSession(engine) as check:
        return (
            await check.execute(select(User.password_hash).where(User.id == user_id))
        ).scalar_one()
