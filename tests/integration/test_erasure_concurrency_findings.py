"""Regression tests for TASK-003 review findings M1 and M4: writers that race GDPR erasure.

Each test parks the writer right after it has checked the target, starts an erasure on a second
connection, then lets both finish. Without a row lock the erasure commits inside the gap; with the
lock it waits for the writer, so the same interleaving works before and after the fix.
"""

from asyncio import Event
from uuid import UUID

from pytest import mark
from pytest_mock import MockerFixture
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from src.core.security import PasswordHasher
from src.models.identity import ImpersonationSession, Profile, User
from src.repositories.users import UserRepository
from src.services.factory import ServiceBuilder, ServiceDeps
from src.services.tenancy import TenantContextService
from tests.fakes.queue import InMemoryJobQueue
from tests.helpers import create_admin, create_user, interleave, make_ctx

pytestmark = mark.integration

_EMAIL = "raced.person@example.com"
_PHONE = "+000000000000"


async def test__impersonation_start__racing_erasure_leaves_no_open_session_or_reason(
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
        AsyncSession(migrated_engine, expire_on_commit=False) as eraser,
    ):
        start = (
            ServiceBuilder(session=writer, queue=job_queue, deps=service_deps)
            .impersonation()
            .start(admin_id=admin, target_id=target, reason=f"help {_EMAIL}", ctx=make_ctx())
        )
        erase = (
            ServiceBuilder(session=eraser, queue=job_queue, deps=service_deps)
            .admin()
            .erase(admin_id=admin, user_id=target, reason=None, ctx=make_ctx())
        )
        await interleave(start, erase, reached=reached, release=release)

    async with AsyncSession(migrated_engine) as check:
        rows = (
            await check.execute(
                select(ImpersonationSession.reason, ImpersonationSession.ended_at).where(
                    ImpersonationSession.target_user_id == target
                )
            )
        ).all()

    assert [(reason, ended_at is not None) for reason, ended_at in rows] == [(None, True)]


async def test__update_me__racing_erasure_does_not_write_personal_data_back(
    migrated_engine: AsyncEngine,
    clean_committed_data: None,
    hasher: PasswordHasher,
    service_deps: ServiceDeps,
    job_queue: InMemoryJobQueue,
    mocker: MockerFixture,
) -> None:
    admin, target = await _admin_and_target(migrated_engine, hasher)
    reached, release = Event(), Event()
    original = UserRepository.get_profile

    async with (
        AsyncSession(migrated_engine, expire_on_commit=False) as writer,
        AsyncSession(migrated_engine, expire_on_commit=False) as eraser,
    ):

        async def _paused(users: UserRepository, user_id: UUID) -> Profile | None:
            profile = await original(users, user_id)
            if not reached.is_set():  # only the first caller, which is PATCH /me
                reached.set()
                await release.wait()
            return profile

        mocker.patch.object(UserRepository, "get_profile", _paused)
        update = (
            ServiceBuilder(session=writer, queue=job_queue, deps=service_deps)
            .profile()
            .update_me(target, {"phone": _PHONE})
        )
        erase = (
            ServiceBuilder(session=eraser, queue=job_queue, deps=service_deps)
            .admin()
            .erase(admin_id=admin, user_id=target, reason=None, ctx=make_ctx())
        )
        await interleave(update, erase, reached=reached, release=release)

    async with AsyncSession(migrated_engine) as check:
        phone = (
            await check.execute(select(Profile.phone).where(Profile.user_id == target))
        ).scalar_one()

    assert phone is None


async def _admin_and_target(engine: AsyncEngine, hasher: PasswordHasher) -> tuple[UUID, UUID]:
    async with AsyncSession(engine, expire_on_commit=False) as setup:
        admin = await create_admin(setup, hasher)
        target = await create_user(setup, hasher, email=_EMAIL)
    return admin.id, target.id
