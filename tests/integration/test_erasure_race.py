from asyncio import Event, create_task, sleep, wait_for
from collections.abc import Sequence
from uuid import UUID, uuid7

from pytest import mark, raises
from pytest_mock import MockerFixture
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from src.core.errors import DomainError, ErrorCode
from src.core.security import PasswordHasher
from src.models.enums import LinkSource, LinkStatus, ShareLinkKind, UserStatus
from src.models.profiles import ShareLink, TrainerPlayerLink
from src.repositories.coaches import CoachRepository
from src.repositories.erasure import ErasureRepository
from src.repositories.players import PlayerRepository
from src.repositories.users import UserRepository
from src.services.factory import ServiceBuilder, ServiceDeps
from tests.fakes.clock import FrozenClock
from tests.fakes.queue import InMemoryJobQueue
from tests.fakes.storage import InMemoryObjectStorage
from tests.helpers import create_admin, create_player_profile, create_trainer, create_user, make_ctx

pytestmark = mark.integration

_BLOCKED_SECONDS = 0.3
_TIMEOUT_SECONDS = 5
_INVITEE = "invitee@example.com"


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


async def test__erase_trainer__waits_for_an_in_flight_share_link_creation(
    migrated_engine: AsyncEngine,
    clean_committed_data: None,
    hasher: PasswordHasher,
    service_deps: ServiceDeps,
    job_queue: InMemoryJobQueue,
    mocker: MockerFixture,
) -> None:
    admin_id, trainer_id = await _committed_admin_and_trainer(migrated_engine, hasher)
    reached, release = Event(), Event()
    original = CoachRepository.is_active_coach_email

    # Parks creation after the trainer check and before the insert, so that only the
    # FOR SHARE lock (not the foreign key of the new row) can hold the erasure back.
    async def _paused(coaches: CoachRepository, email: str) -> bool:
        reached.set()
        await release.wait()
        return await original(coaches, email)

    mocker.patch.object(CoachRepository, "is_active_coach_email", _paused)
    async with (
        AsyncSession(migrated_engine, expire_on_commit=False) as creator,
        AsyncSession(migrated_engine, expire_on_commit=False) as eraser,
    ):
        create = create_task(
            ServiceBuilder(session=creator, queue=job_queue, deps=service_deps)
            .share_links()
            .create(
                trainer_id=trainer_id,
                created_by=trainer_id,
                kind=ShareLinkKind.COACH_UNIQUE,
                target_email=_INVITEE,
            )
        )
        await wait_for(reached.wait(), _TIMEOUT_SECONDS)
        erase = create_task(
            ServiceBuilder(session=eraser, queue=job_queue, deps=service_deps)
            .admin()
            .erase(admin_id=admin_id, user_id=trainer_id, reason=None, ctx=make_ctx())
        )
        await sleep(_BLOCKED_SECONDS)
        erase_was_blocked = not erase.done()
        release.set()
        await wait_for(create, _TIMEOUT_SECONDS)
        with raises(DomainError) as raised:
            await wait_for(erase, _TIMEOUT_SECONDS)

    assert erase_was_blocked
    assert raised.value.code is ErrorCode.TENANT_NOT_EMPTY
    assert raised.value.details == {
        "active_player_links": "0",
        "active_coaches": "0",
        "active_share_links": "1",
    }


async def test__share_link_creation__waits_for_an_in_flight_erasure_and_creates_nothing(
    migrated_engine: AsyncEngine,
    clean_committed_data: None,
    hasher: PasswordHasher,
    service_deps: ServiceDeps,
    job_queue: InMemoryJobQueue,
    mocker: MockerFixture,
) -> None:
    admin_id, trainer_id = await _committed_admin_and_trainer(migrated_engine, hasher)
    reached, release = Event(), Event()
    original = ErasureRepository.delete_availability

    # A late step of the erasure transaction: the trainer is anonymised but not committed.
    async def _paused(
        erasure: ErasureRepository, profile_ids: list[UUID], user_ids: list[UUID]
    ) -> None:
        reached.set()
        await release.wait()
        await original(erasure, profile_ids, user_ids)

    mocker.patch.object(ErasureRepository, "delete_availability", _paused)
    async with (
        AsyncSession(migrated_engine, expire_on_commit=False) as creator,
        AsyncSession(migrated_engine, expire_on_commit=False) as eraser,
    ):
        erase = create_task(
            ServiceBuilder(session=eraser, queue=job_queue, deps=service_deps)
            .admin()
            .erase(admin_id=admin_id, user_id=trainer_id, reason=None, ctx=make_ctx())
        )
        await wait_for(reached.wait(), _TIMEOUT_SECONDS)
        create = create_task(
            ServiceBuilder(session=creator, queue=job_queue, deps=service_deps)
            .share_links()
            .create(
                trainer_id=trainer_id,
                created_by=trainer_id,
                kind=ShareLinkKind.PLAYER_STATIC,
                target_email=None,
            )
        )
        await sleep(_BLOCKED_SECONDS)
        create_was_blocked = not create.done()
        release.set()
        await wait_for(erase, _TIMEOUT_SECONDS)
        with raises(DomainError) as raised:
            await wait_for(create, _TIMEOUT_SECONDS)

    async with AsyncSession(migrated_engine) as check:
        link_count = await check.scalar(select(func.count()).select_from(ShareLink))

    assert create_was_blocked
    assert raised.value.code is ErrorCode.NOT_FOUND
    assert link_count == 0


async def test__avatar_confirm__waits_for_an_in_flight_erasure_and_saves_nothing(
    migrated_engine: AsyncEngine,
    clean_committed_data: None,
    hasher: PasswordHasher,
    service_deps: ServiceDeps,
    job_queue: InMemoryJobQueue,
    object_storage: InMemoryObjectStorage,
    mocker: MockerFixture,
) -> None:
    async with AsyncSession(migrated_engine, expire_on_commit=False) as setup:
        admin = await create_admin(setup, hasher)
        user = await create_user(setup, hasher)
    reached, release = Event(), Event()
    original = ErasureRepository.delete_availability

    # A late step of the erasure transaction: the user is anonymised but not committed.
    async def _paused(
        erasure: ErasureRepository, profile_ids: list[UUID], user_ids: list[UUID]
    ) -> None:
        reached.set()
        await release.wait()
        await original(erasure, profile_ids, user_ids)

    mocker.patch.object(ErasureRepository, "delete_availability", _paused)
    async with (
        AsyncSession(migrated_engine, expire_on_commit=False) as uploader,
        AsyncSession(migrated_engine, expire_on_commit=False) as eraser,
    ):
        avatars = ServiceBuilder(session=uploader, queue=job_queue, deps=service_deps).avatars()
        upload = await avatars.upload_url(user.id, "image/png", 100)
        object_storage.put(upload.object_key, b"\x89PNG\r\n\x1a\n")
        erase = create_task(
            ServiceBuilder(session=eraser, queue=job_queue, deps=service_deps)
            .admin()
            .erase(admin_id=admin.id, user_id=user.id, reason=None, ctx=make_ctx())
        )
        await wait_for(reached.wait(), _TIMEOUT_SECONDS)
        confirm = create_task(avatars.confirm(user.id, upload.object_key))
        await sleep(_BLOCKED_SECONDS)
        confirm_was_blocked = not confirm.done()
        release.set()
        await wait_for(erase, _TIMEOUT_SECONDS)
        with raises(DomainError) as raised:
            await wait_for(confirm, _TIMEOUT_SECONDS)

    async with AsyncSession(migrated_engine) as check:
        profile = await UserRepository(check).get_profile(user.id)

    assert confirm_was_blocked
    assert raised.value.code is ErrorCode.UNAUTHENTICATED
    assert profile is not None
    assert profile.avatar_key is None


async def test__erase_child_login__does_not_deadlock_with_the_parent_deleting_the_dependent(
    migrated_engine: AsyncEngine,
    clean_committed_data: None,
    hasher: PasswordHasher,
    service_deps: ServiceDeps,
    job_queue: InMemoryJobQueue,
    mocker: MockerFixture,
) -> None:
    async with AsyncSession(migrated_engine, expire_on_commit=False) as setup:
        admin = await create_admin(setup, hasher)
        parent = await create_user(setup, hasher, email="parent@example.com")
        child = await create_user(setup, hasher, email="child@example.com")
        kid = await create_player_profile(setup, parent, is_dependent=True, login_user=child)
    reached, release = Event(), Event()
    original = PlayerRepository.active_links

    # Parks delete while it holds the profile lock and before it locks the child user.
    async def _paused(
        players: PlayerRepository, player_id: UUID, *, for_update: bool = False
    ) -> Sequence[TrainerPlayerLink]:
        links = await original(players, player_id, for_update=for_update)
        if for_update:
            reached.set()
            await release.wait()
        return links

    mocker.patch.object(PlayerRepository, "active_links", _paused)
    async with (
        AsyncSession(migrated_engine, expire_on_commit=False) as deleter,
        AsyncSession(migrated_engine, expire_on_commit=False) as eraser,
    ):
        delete = create_task(
            ServiceBuilder(session=deleter, queue=job_queue, deps=service_deps)
            .players()
            .delete(parent.id, kid.id)
        )
        await wait_for(reached.wait(), _TIMEOUT_SECONDS)
        erase = create_task(
            ServiceBuilder(session=eraser, queue=job_queue, deps=service_deps)
            .admin()
            .erase(admin_id=admin.id, user_id=child.id, reason=None, ctx=make_ctx())
        )
        await sleep(_BLOCKED_SECONDS)
        erase_was_blocked = not erase.done()
        release.set()
        await wait_for(delete, _TIMEOUT_SECONDS)
        await wait_for(erase, _TIMEOUT_SECONDS)

    async with AsyncSession(migrated_engine) as check:
        erased = await UserRepository(check).get_by_id(child.id)

    assert erase_was_blocked
    assert erased is not None
    assert erased.status is UserStatus.DELETED


async def _committed_admin_and_trainer(
    engine: AsyncEngine, hasher: PasswordHasher
) -> tuple[UUID, UUID]:
    async with AsyncSession(engine, expire_on_commit=False) as setup:
        admin = await create_admin(setup, hasher)
        trainer = await create_trainer(setup, hasher)
    return admin.id, trainer.id
