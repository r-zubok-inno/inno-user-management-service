"""Row locks of child login creation and removal, on real committed transactions.

Each test holds one row in a competing transaction, starts the service call, then commits.
"""

from asyncio import create_task, sleep, wait_for
from uuid import UUID

from pytest import mark, raises
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from src.core.errors import DomainError, ErrorCode
from src.core.security import PasswordHasher
from src.models.audit import AuditLog
from src.models.enums import UserStatus
from src.models.identity import User
from src.repositories.players import PlayerRepository
from src.repositories.users import UserRepository
from src.services.factory import ServiceBuilder, ServiceDeps
from tests.conftest import STRONG_PASSWORD
from tests.fakes.queue import InMemoryJobQueue
from tests.helpers import create_player_profile, create_user

pytestmark = mark.integration

_BLOCKED_SECONDS = 0.3
_TIMEOUT_SECONDS = 5
_USERNAME = "kid.one"


async def test__child_login__create_waits_for_the_owner_lock_and_sees_the_deactivation(
    migrated_engine: AsyncEngine,
    clean_committed_data: None,
    hasher: PasswordHasher,
    service_deps: ServiceDeps,
    job_queue: InMemoryJobQueue,
) -> None:
    parent_id, dependent_id = await _committed_family(migrated_engine, hasher)
    async with (
        AsyncSession(migrated_engine, expire_on_commit=False) as holder,
        AsyncSession(migrated_engine, expire_on_commit=False) as session,
    ):
        service = ServiceBuilder(session=session, queue=job_queue, deps=service_deps)
        async with holder.begin():
            parent = await UserRepository(holder).get_for_update(parent_id)
            assert parent is not None
            parent.status = UserStatus.INACTIVE
            await holder.flush()
            create = create_task(
                service.child_logins().create(
                    parent_id,
                    dependent_id,
                    username=_USERNAME,
                    password=STRONG_PASSWORD,
                    email=None,
                )
            )
            await sleep(_BLOCKED_SECONDS)
            assert not create.done()
        with raises(DomainError) as raised:
            await wait_for(create, _TIMEOUT_SECONDS)

    assert raised.value.code is ErrorCode.NOT_FOUND
    assert await _child_user_id(migrated_engine) is None


async def test__child_login__create_waits_for_the_dependent_lock_and_sees_the_removal(
    migrated_engine: AsyncEngine,
    clean_committed_data: None,
    hasher: PasswordHasher,
    service_deps: ServiceDeps,
    job_queue: InMemoryJobQueue,
) -> None:
    parent_id, dependent_id = await _committed_family(migrated_engine, hasher)
    async with (
        AsyncSession(migrated_engine, expire_on_commit=False) as holder,
        AsyncSession(migrated_engine, expire_on_commit=False) as session,
    ):
        service = ServiceBuilder(session=session, queue=job_queue, deps=service_deps)
        async with holder.begin():
            dependent = await PlayerRepository(holder).get_owned_dependent(
                parent_id, dependent_id, for_update=True
            )
            assert dependent is not None
            dependent.is_active = False
            await holder.flush()
            create = create_task(
                service.child_logins().create(
                    parent_id,
                    dependent_id,
                    username=_USERNAME,
                    password=STRONG_PASSWORD,
                    email=None,
                )
            )
            await sleep(_BLOCKED_SECONDS)
            assert not create.done()
        with raises(DomainError) as raised:
            await wait_for(create, _TIMEOUT_SECONDS)

    assert raised.value.code is ErrorCode.NOT_FOUND
    assert await _child_user_id(migrated_engine) is None


async def test__child_login__removal_waits_for_the_child_lock_and_does_not_disable_twice(
    migrated_engine: AsyncEngine,
    clean_committed_data: None,
    hasher: PasswordHasher,
    service_deps: ServiceDeps,
    job_queue: InMemoryJobQueue,
) -> None:
    parent_id, dependent_id = await _committed_family(migrated_engine, hasher)
    async with (
        AsyncSession(migrated_engine, expire_on_commit=False) as holder,
        AsyncSession(migrated_engine, expire_on_commit=False) as session,
    ):
        service = ServiceBuilder(session=session, queue=job_queue, deps=service_deps)
        created = await service.child_logins().create(
            parent_id, dependent_id, username=_USERNAME, password=STRONG_PASSWORD, email=None
        )
        async with holder.begin():
            child = await UserRepository(holder).get_for_update(created.user_id)
            assert child is not None
            child.status = UserStatus.INACTIVE  # as an admin deactivation would
            await holder.flush()
            removal = create_task(service.players().delete(parent_id, dependent_id))
            await sleep(_BLOCKED_SECONDS)
            assert not removal.done()
        await wait_for(removal, _TIMEOUT_SECONDS)

    async with AsyncSession(migrated_engine) as check:
        disabled = await check.execute(
            select(AuditLog.id).where(AuditLog.action == "player.child_login_disabled")
        )
        assert disabled.all() == []


async def _committed_family(engine: AsyncEngine, hasher: PasswordHasher) -> tuple[UUID, UUID]:
    async with AsyncSession(engine, expire_on_commit=False) as setup:
        parent = await create_user(setup, hasher, email="parent@example.com")
        dependent = await create_player_profile(
            setup, parent, display_name="Kid", is_dependent=True
        )
    return parent.id, dependent.id


async def _child_user_id(engine: AsyncEngine) -> UUID | None:
    async with AsyncSession(engine) as session:
        result = await session.execute(select(User.id).where(User.username == _USERNAME))
        return result.scalar_one_or_none()
