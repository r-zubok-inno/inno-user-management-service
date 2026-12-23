from asyncio import create_task, sleep
from uuid import uuid7

from pytest import mark, raises
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from src.core.errors import DomainError, ErrorCode
from src.core.security import PasswordHasher
from src.models.enums import LinkSource, LinkStatus
from src.models.profiles import TrainerPlayerLink
from src.repositories.users import UserRepository
from src.services.factory import ServiceBuilder, ServiceDeps
from tests.fakes.clock import FrozenClock
from tests.fakes.queue import InMemoryJobQueue
from tests.helpers import create_admin, create_player_profile, create_trainer, create_user, make_ctx

pytestmark = mark.integration

_BLOCKED_SECONDS = 0.3


async def test__erase_trainer__waits_for_an_in_flight_link_then_reports_tenant_not_empty(
    migrated_engine: AsyncEngine,
    clean_committed_data: None,
    hasher: PasswordHasher,
    clock: FrozenClock,
    service_deps: ServiceDeps,
    job_queue: InMemoryJobQueue,
) -> None:
    async with AsyncSession(migrated_engine, expire_on_commit=False) as setup:
        admin = await create_admin(setup, hasher)
        trainer = await create_trainer(setup, hasher)
        parent = await create_user(setup, hasher, email="parent@example.com")
        kid = await create_player_profile(setup, parent, is_dependent=True)
    async with (
        AsyncSession(migrated_engine, expire_on_commit=False) as redeem,
        AsyncSession(migrated_engine, expire_on_commit=False) as eraser,
    ):
        eraser_service = ServiceBuilder(session=eraser, queue=job_queue, deps=service_deps).admin()
        async with redeem.begin():
            # What every occupancy-creating path does first (R-02 race control, step 2).
            assert await UserRepository(redeem).lock_active_trainer_for_share(trainer.id)
            redeem.add(
                TrainerPlayerLink(
                    id=uuid7(),
                    trainer_id=trainer.id,
                    player_profile_id=kid.id,
                    source=LinkSource.PARENT,
                    linked_at=clock.now(),
                    status=LinkStatus.ACTIVE,
                )
            )
            await redeem.flush()
            erase = create_task(
                eraser_service.erase(
                    admin_id=admin.id, user_id=trainer.id, reason=None, ctx=make_ctx()
                )
            )
            await sleep(_BLOCKED_SECONDS)
            assert not erase.done()  # blocked on the trainer row lock, not racing past it
        with raises(DomainError) as raised:
            await erase

    assert raised.value.code is ErrorCode.TENANT_NOT_EMPTY
    assert raised.value.details == {
        "active_player_links": "1",
        "active_coaches": "0",
        "active_share_links": "0",
    }


async def test__lock_active_trainer_for_share__is_false_once_the_trainer_is_erased(
    migrated_engine: AsyncEngine,
    clean_committed_data: None,
    hasher: PasswordHasher,
    service_deps: ServiceDeps,
    job_queue: InMemoryJobQueue,
) -> None:
    async with AsyncSession(migrated_engine, expire_on_commit=False) as setup:
        admin = await create_admin(setup, hasher)
        trainer = await create_trainer(setup, hasher)
    async with AsyncSession(migrated_engine, expire_on_commit=False) as session:
        await (
            ServiceBuilder(session=session, queue=job_queue, deps=service_deps)
            .admin()
            .erase(admin_id=admin.id, user_id=trainer.id, reason=None, ctx=make_ctx())
        )
    async with AsyncSession(migrated_engine, expire_on_commit=False) as redeem, redeem.begin():
        locked = await UserRepository(redeem).lock_active_trainer_for_share(trainer.id)

    assert locked is False
