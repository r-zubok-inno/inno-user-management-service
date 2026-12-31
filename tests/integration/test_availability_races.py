"""Locks of availability writes, on real committed transactions.

Each test holds a lock in a competing transaction, starts the service call, then commits.
"""

from asyncio import create_task, sleep, wait_for
from datetime import time
from uuid import UUID

from pytest import mark, raises
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from src.core.availability import Window
from src.core.errors import DomainError, ErrorCode
from src.core.security import PasswordHasher
from src.models.enums import AvailabilitySubject, Role, UserStatus
from src.models.profiles import AvailabilityWindow
from src.repositories.availability import AvailabilityRepository
from src.repositories.users import UserRepository
from src.services.factory import ServiceBuilder, ServiceDeps
from tests.fakes.queue import InMemoryJobQueue
from tests.helpers import create_player_profile, create_user

pytestmark = mark.integration

_BLOCKED_SECONDS = 0.3
_TIMEOUT_SECONDS = 5
_MON_MORNING = Window(0, time(9, 0), time(11, 0))
_MON_EVENING = Window(0, time(18, 0), time(20, 0))


@mark.parametrize("for_dependent", [False, True], ids=["own", "dependent"])
async def test__availability__replace_waits_for_the_caller_lock_and_sees_the_deactivation(
    migrated_engine: AsyncEngine,
    clean_committed_data: None,
    hasher: PasswordHasher,
    service_deps: ServiceDeps,
    job_queue: InMemoryJobQueue,
    for_dependent: bool,
) -> None:
    parent_id, _, kid_id = await _committed_family(migrated_engine, hasher)
    async with (
        AsyncSession(migrated_engine, expire_on_commit=False) as holder,
        AsyncSession(migrated_engine, expire_on_commit=False) as session,
    ):
        service = ServiceBuilder(session=session, queue=job_queue, deps=service_deps).availability()
        async with holder.begin():
            parent = await UserRepository(holder).get_for_update(parent_id)
            assert parent is not None
            parent.status = UserStatus.INACTIVE
            await holder.flush()
            replace = create_task(
                service.replace_dependent(parent_id, kid_id, [_MON_MORNING])
                if for_dependent
                else service.replace_own(parent_id, Role.PLAYER, [_MON_MORNING])
            )
            await sleep(_BLOCKED_SECONDS)
            assert not replace.done()
        with raises(DomainError) as raised:
            await wait_for(replace, _TIMEOUT_SECONDS)

    assert raised.value.code is ErrorCode.NOT_FOUND
    assert await _stored_start_times(migrated_engine) == []


async def test__availability__child_replace_waits_for_another_writer_of_the_same_week(
    migrated_engine: AsyncEngine,
    clean_committed_data: None,
    hasher: PasswordHasher,
    service_deps: ServiceDeps,
    job_queue: InMemoryJobQueue,
) -> None:
    """A parent and a child lock different user rows, so only the per-subject lock orders them.

    The windows do not overlap: without that lock both sets would be stored.
    """
    _, child_id, kid_id = await _committed_family(migrated_engine, hasher)
    async with (
        AsyncSession(migrated_engine, expire_on_commit=False) as holder,
        AsyncSession(migrated_engine, expire_on_commit=False) as session,
    ):
        service = ServiceBuilder(session=session, queue=job_queue, deps=service_deps).availability()
        async with holder.begin():
            await AvailabilityRepository(holder).replace(
                AvailabilitySubject.PLAYER, kid_id, [_MON_MORNING]
            )
            replace = create_task(service.replace_own(child_id, Role.PLAYER, [_MON_EVENING]))
            await sleep(_BLOCKED_SECONDS)
            assert not replace.done()
        await wait_for(replace, _TIMEOUT_SECONDS)

    assert await _stored_start_times(migrated_engine) == [_MON_EVENING.start_time]


async def _committed_family(engine: AsyncEngine, hasher: PasswordHasher) -> tuple[UUID, UUID, UUID]:
    """Parent user id, child user id, dependent profile id. The parent also has an own profile."""
    async with AsyncSession(engine, expire_on_commit=False) as setup:
        parent = await create_user(setup, hasher, email="parent@example.com")
        child = await create_user(setup, hasher, email="kid@example.com")
        await create_player_profile(setup, parent)
        kid = await create_player_profile(
            setup, parent, display_name="Kid", is_dependent=True, login_user=child
        )
    return parent.id, child.id, kid.id


async def _stored_start_times(engine: AsyncEngine) -> list[time]:
    async with AsyncSession(engine) as session:
        result = await session.execute(
            select(AvailabilityWindow.start_time).order_by(AvailabilityWindow.start_time)
        )
        return list(result.scalars())
