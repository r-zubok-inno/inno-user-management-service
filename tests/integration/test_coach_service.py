from asyncio import Event, create_task, sleep, wait_for
from uuid import UUID, uuid4

from fakeredis import FakeAsyncRedis
from pytest import fixture, mark, raises
from pytest_mock import MockerFixture
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from src.core.errors import DomainError, ErrorCode
from src.core.pagination import PageRequest, decode_cursor
from src.core.security import PasswordHasher
from src.models.audit import AuditLog
from src.models.enums import Role, UserStatus
from src.models.identity import User
from src.models.profiles import CoachProfile
from src.repositories.coaches import CoachRepository
from src.repositories.tenancy import TenancyRepository
from src.services.factory import ServiceBuilder, ServiceDeps
from src.services.principal_cache import PrincipalCache, PrincipalState
from src.services.tenancy import TenantContextService
from tests.fakes.queue import InMemoryJobQueue
from tests.helpers import create_admin, create_coach, create_trainer, interleave, make_ctx, read

pytestmark = mark.integration

_BLOCKED_SECONDS = 0.3
_TIMEOUT_SECONDS = 5


@fixture
async def trainer(db_session: AsyncSession, hasher: PasswordHasher) -> User:
    return await create_trainer(db_session, hasher)


@fixture
async def other_trainer(db_session: AsyncSession, hasher: PasswordHasher) -> User:
    return await create_trainer(db_session, hasher, email="o@example.com", slug="o")


async def test__coach_service__list_holds_only_the_trainers_coaches_with_keyset_paging(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    hasher: PasswordHasher,
    trainer: User,
    other_trainer: User,
) -> None:
    _, first = await create_coach(db_session, hasher, trainer, email="a@example.com")
    _, second = await create_coach(db_session, hasher, trainer, email="b@example.com")
    await create_coach(db_session, hasher, other_trainer, email="c@example.com")
    service = builder.coaches()

    page_one, cursor = await service.list_for_trainer(trainer.id, PageRequest(1, None))
    assert cursor is not None
    page_two, end = await service.list_for_trainer(
        trainer.id, PageRequest(1, decode_cursor(cursor))
    )

    assert [row.coach.id for row in (*page_one, *page_two)] == [first.id, second.id]
    assert end is None


@mark.parametrize("is_active", [True, False])
async def test__coach_service__list_filters_by_active_state(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    hasher: PasswordHasher,
    trainer: User,
    is_active: bool,
) -> None:
    rows = {}
    for state in (True, False):
        _, rows[state] = await create_coach(
            db_session, hasher, trainer, email=f"{state}@example.com", is_active=state
        )

    found, _ = await builder.coaches().list_for_trainer(
        trainer.id, PageRequest(10, None), is_active=is_active
    )

    assert [row.coach.id for row in found] == [rows[is_active].id]


async def test__coach_service__deactivate_audits_and_drops_the_tenant_context(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    hasher: PasswordHasher,
    redis: FakeAsyncRedis,
    trainer: User,
) -> None:
    coach, row = await create_coach(db_session, hasher, trainer)
    cache = PrincipalCache(redis, ttl_seconds=30)
    state = PrincipalState(Role.COACH, UserStatus.ACTIVE, False, True, True)
    await cache.set(coach.id, trainer.id, state, generation=await cache.generation(coach.id))
    admin_id = uuid4()

    result = await builder.coaches().deactivate(
        trainer_id=trainer.id, coach_id=row.id, act_user_id=admin_id, ctx=make_ctx()
    )

    audit = await read(db_session, lambda s: s.scalars(select(AuditLog)))
    assert [
        (e.action, e.actor_user_id, e.act_user_id, e.target_type, e.target_id, e.metadata_)
        for e in audit
    ] == [
        (
            "coach.deactivated",
            trainer.id,
            admin_id,
            "coach_profile",
            row.id,
            {"trainer_id": str(trainer.id)},
        )
    ]
    assert result.coach.is_active is False
    assert await cache.get(coach.id, trainer.id) is None
    async with db_session.begin():
        context = TenantContextService(TenancyRepository(db_session))
        assert await context.is_valid(coach, trainer.id) is False


async def test__coach_service__second_deactivation_is_a_state_conflict(
    db_session: AsyncSession, builder: ServiceBuilder, hasher: PasswordHasher, trainer: User
) -> None:
    _, row = await create_coach(db_session, hasher, trainer, is_active=False)

    with raises(DomainError) as raised:
        await builder.coaches().deactivate(trainer_id=trainer.id, coach_id=row.id)

    assert raised.value.code is ErrorCode.INVALID_STATE_TRANSITION


async def test__coach_service__another_trainers_coach_is_not_found(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    hasher: PasswordHasher,
    trainer: User,
    other_trainer: User,
) -> None:
    _, row = await create_coach(db_session, hasher, other_trainer)

    coach_id = row.id  # the rollback below expires `row`

    with raises(DomainError) as raised:
        await builder.coaches().deactivate(trainer_id=trainer.id, coach_id=coach_id)

    assert raised.value.code is ErrorCode.NOT_FOUND
    stored = await read(db_session, lambda s: s.get(CoachProfile, coach_id))
    assert stored is not None
    assert stored.is_active


async def test__coach_service__update_own_changes_only_the_sent_fields(
    db_session: AsyncSession, builder: ServiceBuilder, hasher: PasswordHasher, trainer: User
) -> None:
    coach, _ = await create_coach(db_session, hasher, trainer)
    service = builder.coaches()
    certifications = [{"name": "ITF 1", "issuer": None, "year": 2020}]
    await service.update_own(coach.id, {"bio": "Ex pro", "credentials": "MSc"})

    await service.update_own(
        coach.id, {"credentials": None, "certifications": certifications, "is_public": True}
    )
    row = await service.get_own(coach.id)

    assert (row.bio, row.credentials, row.certifications, row.is_public) == (
        "Ex pro",
        None,
        certifications,
        True,
    )


@mark.parametrize("operation", ["get", "update"])
async def test__coach_service__deactivated_coach_has_no_own_profile(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    hasher: PasswordHasher,
    trainer: User,
    operation: str,
) -> None:
    coach, _ = await create_coach(db_session, hasher, trainer, is_active=False)
    service = builder.coaches()

    with raises(DomainError) as raised:
        if operation == "get":
            await service.get_own(coach.id)
        else:
            await service.update_own(coach.id, {"bio": "x"})

    assert raised.value.code is ErrorCode.NOT_FOUND


async def test__coach_service__concurrent_deactivation_waits_for_the_row_lock(
    migrated_engine: AsyncEngine,
    clean_committed_data: None,
    hasher: PasswordHasher,
    service_deps: ServiceDeps,
    job_queue: InMemoryJobQueue,
) -> None:
    async with AsyncSession(migrated_engine, expire_on_commit=False) as setup:
        trainer = await create_trainer(setup, hasher)
        _, row = await create_coach(setup, hasher, trainer)

    async with (
        AsyncSession(migrated_engine, expire_on_commit=False) as holder,
        AsyncSession(migrated_engine, expire_on_commit=False) as session,
    ):
        service = ServiceBuilder(session=session, queue=job_queue, deps=service_deps).coaches()
        async with holder.begin():
            locked = await holder.get(CoachProfile, row.id, with_for_update=True)
            assert locked is not None
            locked.is_active = False
            await holder.flush()
            task = create_task(service.deactivate(trainer_id=trainer.id, coach_id=row.id))
            await sleep(_BLOCKED_SECONDS)
            assert not task.done()
        with raises(DomainError) as raised:
            await wait_for(task, _TIMEOUT_SECONDS)

    assert raised.value.code is ErrorCode.INVALID_STATE_TRANSITION


async def test__coach_service__inactive_user_cannot_update_own_profile(
    db_session: AsyncSession, builder: ServiceBuilder, hasher: PasswordHasher, trainer: User
) -> None:
    coach, row = await create_coach(db_session, hasher, trainer)
    coach_id, row_id = coach.id, row.id  # the rollback below expires the ORM objects
    async with db_session.begin():
        await db_session.execute(
            update(User).where(User.id == coach_id).values(status=UserStatus.INACTIVE)
        )

    with raises(DomainError) as raised:
        await builder.coaches().update_own(coach_id, {"bio": "x"})

    assert raised.value.code is ErrorCode.NOT_FOUND
    stored = await read(db_session, lambda s: s.get(CoachProfile, row_id))
    assert stored is not None
    assert stored.bio is None


async def test__coach_service__update_own_racing_erasure_writes_no_text_back(
    migrated_engine: AsyncEngine,
    clean_committed_data: None,
    hasher: PasswordHasher,
    service_deps: ServiceDeps,
    job_queue: InMemoryJobQueue,
    mocker: MockerFixture,
) -> None:
    async with AsyncSession(migrated_engine, expire_on_commit=False) as setup:
        admin = await create_admin(setup, hasher)
        trainer = await create_trainer(setup, hasher)
        coach, row = await create_coach(setup, hasher, trainer)
    reached, release = Event(), Event()
    original = CoachRepository.get_active_by_user

    # Parks the update after its checks and before its write.
    async def _paused(
        coaches: CoachRepository, user_id: UUID, *, for_update: bool = False
    ) -> CoachProfile | None:
        found = await original(coaches, user_id, for_update=for_update)
        reached.set()
        await release.wait()
        return found

    mocker.patch.object(CoachRepository, "get_active_by_user", _paused)
    async with (
        AsyncSession(migrated_engine, expire_on_commit=False) as writer,
        AsyncSession(migrated_engine, expire_on_commit=False) as eraser,
    ):
        write = (
            ServiceBuilder(session=writer, queue=job_queue, deps=service_deps)
            .coaches()
            .update_own(coach.id, {"bio": "Ex pro"})
        )
        erase = (
            ServiceBuilder(session=eraser, queue=job_queue, deps=service_deps)
            .admin()
            .erase(admin_id=admin.id, user_id=coach.id, reason=None, ctx=make_ctx())
        )
        await interleave(write, erase, reached=reached, release=release)

    async with AsyncSession(migrated_engine) as check:
        bio = await check.scalar(select(CoachProfile.bio).where(CoachProfile.id == row.id))

    assert bio is None


async def test__coach_service__update_own_waits_for_a_deactivation_and_writes_nothing(
    migrated_engine: AsyncEngine,
    clean_committed_data: None,
    hasher: PasswordHasher,
    service_deps: ServiceDeps,
    job_queue: InMemoryJobQueue,
) -> None:
    async with AsyncSession(migrated_engine, expire_on_commit=False) as setup:
        trainer = await create_trainer(setup, hasher)
        coach, row = await create_coach(setup, hasher, trainer)

    async with (
        AsyncSession(migrated_engine, expire_on_commit=False) as holder,
        AsyncSession(migrated_engine, expire_on_commit=False) as session,
    ):
        service = ServiceBuilder(session=session, queue=job_queue, deps=service_deps).coaches()
        async with holder.begin():
            locked = await holder.get(CoachProfile, row.id, with_for_update=True)
            assert locked is not None
            locked.is_active = False
            await holder.flush()
            task = create_task(service.update_own(coach.id, {"bio": "x"}))
            await sleep(_BLOCKED_SECONDS)
            assert not task.done()
        with raises(DomainError) as raised:
            await wait_for(task, _TIMEOUT_SECONDS)

    async with AsyncSession(migrated_engine) as check:
        bio = await check.scalar(select(CoachProfile.bio).where(CoachProfile.id == row.id))

    assert raised.value.code is ErrorCode.NOT_FOUND
    assert bio is None
