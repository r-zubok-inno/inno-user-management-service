"""Share-link redemption under contention, on real committed transactions."""

from asyncio import Semaphore, create_task, gather, sleep, wait_for
from collections import Counter
from datetime import timedelta
from uuid import UUID

from pytest import mark, raises
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from src.core.errors import DomainError, ErrorCode
from src.core.security import PasswordHasher
from src.models.enums import ShareLinkKind, UserStatus
from src.models.identity import User
from src.models.profiles import CoachProfile, PlayerProfile, ShareLink, TrainerPlayerLink
from src.repositories.users import UserRepository
from src.services.factory import ServiceBuilder, ServiceDeps
from src.services.registration import NewAccount
from tests.conftest import START, STRONG_PASSWORD
from tests.fakes.queue import InMemoryJobQueue
from tests.helpers import create_share_link, create_trainer, create_user, make_ctx

pytestmark = mark.integration

# Below the pool limit (5 + 10 overflow): the pool must not be the thing under test.
_PARALLEL = 10
_EMAIL = "invitee@example.com"
_BLOCKED_SECONDS = 0.3
_TIMEOUT_SECONDS = 5


async def test__registration_race__single_use_coach_link_has_one_winner(
    migrated_engine: AsyncEngine,
    clean_committed_data: None,
    hasher: PasswordHasher,
    service_deps: ServiceDeps,
) -> None:
    _, link = await _committed_link(migrated_engine, hasher, ShareLinkKind.COACH_UNIQUE)

    outcomes = await _register_all(migrated_engine, service_deps, link.code, [_EMAIL] * 20)

    assert Counter(outcomes) == {None: 1, ErrorCode.SHARE_LINK_INVALID: 19}
    assert await _count(migrated_engine, CoachProfile) == 1
    assert await _use_count(migrated_engine, link.id) == 1


async def test__registration_race__static_link_loses_no_writes_over_200_signups(
    migrated_engine: AsyncEngine,
    clean_committed_data: None,
    hasher: PasswordHasher,
    service_deps: ServiceDeps,
) -> None:
    _, link = await _committed_link(migrated_engine, hasher, ShareLinkKind.PLAYER_STATIC)
    emails = [f"player{number}@example.com" for number in range(200)]

    outcomes = await _register_all(migrated_engine, service_deps, link.code, emails)

    assert Counter(outcomes) == {None: 200}
    assert await _count(migrated_engine, TrainerPlayerLink) == 200
    assert await _use_count(migrated_engine, link.id) == 200


async def test__registration_race__signup_locks_the_link_row_only_to_count_the_use(
    migrated_engine: AsyncEngine,
    clean_committed_data: None,
    hasher: PasswordHasher,
    service_deps: ServiceDeps,
) -> None:
    _, link = await _committed_link(migrated_engine, hasher, ShareLinkKind.PLAYER_STATIC)
    waiting = text(
        "SELECT query FROM pg_stat_activity "
        "WHERE datname = current_database() AND wait_event_type = 'Lock'"
    )
    async with AsyncSession(migrated_engine) as holder, AsyncSession(migrated_engine) as observer:
        async with holder.begin():
            # The lock another signup holds between its use count update and its commit.
            held = select(ShareLink.id).where(ShareLink.id == link.id)
            await holder.execute(held.with_for_update(key_share=True))
            register = create_task(_register(migrated_engine, service_deps, link.code, _EMAIL))
            await sleep(_BLOCKED_SECONDS)
            blocked = (await observer.execute(waiting)).scalars().all()
        outcome = await wait_for(register, _TIMEOUT_SECONDS)

    assert [query.split()[:2] for query in blocked] == [["UPDATE", "share_links"]]
    assert outcome is None


async def test__registration_race__redemption_does_not_wait_for_foreign_key_locks(
    migrated_engine: AsyncEngine,
    clean_committed_data: None,
    hasher: PasswordHasher,
    service_deps: ServiceDeps,
) -> None:
    # A coach invite takes the early link lock, which `FOR UPDATE` would make wait here.
    _, link = await _committed_link(migrated_engine, hasher, ShareLinkKind.COACH_UNIQUE)
    async with AsyncSession(migrated_engine) as holder, holder.begin():
        # The lock a row referencing the link takes until its transaction ends.
        held = select(ShareLink.id).where(ShareLink.id == link.id)
        await holder.execute(held.with_for_update(read=True, key_share=True))
        register = _register(migrated_engine, service_deps, link.code, _EMAIL)
        outcome = await wait_for(register, _TIMEOUT_SECONDS)

    assert outcome is None


async def test__registration_race__same_email_yields_one_account(
    migrated_engine: AsyncEngine,
    clean_committed_data: None,
    hasher: PasswordHasher,
    service_deps: ServiceDeps,
) -> None:
    _, link = await _committed_link(migrated_engine, hasher, ShareLinkKind.PLAYER_STATIC)

    outcomes = await _register_all(migrated_engine, service_deps, link.code, [_EMAIL] * 10)

    assert Counter(outcomes) == {None: 1, ErrorCode.ACCOUNT_EXISTS: 9}


async def test__registration_race__repeated_redeem_by_one_player_counts_once(
    migrated_engine: AsyncEngine,
    clean_committed_data: None,
    hasher: PasswordHasher,
    service_deps: ServiceDeps,
) -> None:
    _, link = await _committed_link(migrated_engine, hasher, ShareLinkKind.PLAYER_STATIC)
    async with AsyncSession(migrated_engine, expire_on_commit=False) as session:
        player = await create_user(session, hasher, email_verified=True)

    async def redeem() -> bool:
        async with AsyncSession(migrated_engine, expire_on_commit=False) as session:
            builder = ServiceBuilder(session=session, queue=InMemoryJobQueue(), deps=service_deps)
            result = await builder.registration().redeem(
                link.code, user_id=player.id, player_profile_ids=[], ctx=make_ctx()
            )
        return result.already_linked

    outcomes = await gather(*(redeem() for _ in range(_PARALLEL)))

    assert Counter(outcomes) == {False: 1, True: _PARALLEL - 1}
    assert await _use_count(migrated_engine, link.id) == 1


async def test__registration_race__one_player_redeeming_two_trainers_links_gets_one_profile(
    migrated_engine: AsyncEngine,
    clean_committed_data: None,
    hasher: PasswordHasher,
    service_deps: ServiceDeps,
) -> None:
    # Different trainers and links: only the caller row lock serializes the own-profile creation.
    first_trainer, first_link = await _committed_link(
        migrated_engine, hasher, ShareLinkKind.PLAYER_STATIC
    )
    async with AsyncSession(migrated_engine, expire_on_commit=False) as session:
        second_trainer = await create_trainer(
            session, hasher, email="other@example.com", slug="other"
        )
        second_link = await create_share_link(session, second_trainer)
        player = await create_user(session, hasher, email_verified=True)

    async def redeem(code: str) -> bool:
        async with AsyncSession(migrated_engine, expire_on_commit=False) as session:
            builder = ServiceBuilder(session=session, queue=InMemoryJobQueue(), deps=service_deps)
            result = await builder.registration().redeem(
                code, user_id=player.id, player_profile_ids=[], ctx=make_ctx()
            )
        return result.already_linked

    async with AsyncSession(migrated_engine) as holder:
        async with holder.begin():
            # Holding both trainer rows lines the two redemptions up, then frees them together.
            for trainer in (first_trainer, second_trainer):
                assert await UserRepository(holder).get_for_update(trainer.id) is not None
            redeems = [create_task(redeem(link.code)) for link in (first_link, second_link)]
            await sleep(_BLOCKED_SECONDS)
            assert not any(task.done() for task in redeems)
        outcomes = await wait_for(gather(*redeems), _TIMEOUT_SECONDS)

    assert outcomes == [False, False]
    assert await _count(migrated_engine, PlayerProfile) == 1
    assert await _count(migrated_engine, TrainerPlayerLink) == 2
    assert await _use_count(migrated_engine, first_link.id) == 1
    assert await _use_count(migrated_engine, second_link.id) == 1


@mark.parametrize("target", ["trainer", "link"])
async def test__registration_race__waits_for_a_competing_deactivation_and_fails(
    migrated_engine: AsyncEngine,
    clean_committed_data: None,
    hasher: PasswordHasher,
    service_deps: ServiceDeps,
    target: str,
) -> None:
    trainer, link = await _committed_link(migrated_engine, hasher, ShareLinkKind.PLAYER_STATIC)
    async with AsyncSession(migrated_engine, expire_on_commit=False) as holder:
        async with holder.begin():
            if target == "trainer":
                locked = await UserRepository(holder).get_for_update(trainer.id)
                assert locked is not None
                locked.status = UserStatus.INACTIVE
            else:
                row = await holder.get(ShareLink, link.id)
                assert row is not None
                row.is_active = False
            await holder.flush()
            register = create_task(_register(migrated_engine, service_deps, link.code, _EMAIL))
            await sleep(_BLOCKED_SECONDS)
            assert not register.done()
        outcome = await wait_for(register, _TIMEOUT_SECONDS)

    assert outcome is ErrorCode.SHARE_LINK_INVALID


async def test__registration_race__trainer_redeem_is_refused_without_waiting_for_the_trainer_row(
    migrated_engine: AsyncEngine,
    clean_committed_data: None,
    hasher: PasswordHasher,
    service_deps: ServiceDeps,
) -> None:
    # Two trainers redeeming each other's links deadlock if the caller reaches the link lock.
    trainer, link = await _committed_link(migrated_engine, hasher, ShareLinkKind.PLAYER_STATIC)
    async with AsyncSession(migrated_engine, expire_on_commit=False) as session:
        caller = await create_trainer(session, hasher, email="other@example.com", slug="other")
    async with (
        AsyncSession(migrated_engine, expire_on_commit=False) as holder,
        AsyncSession(migrated_engine, expire_on_commit=False) as session,
    ):
        builder = ServiceBuilder(session=session, queue=InMemoryJobQueue(), deps=service_deps)
        async with holder.begin():
            locked = await UserRepository(holder).get_for_update(trainer.id)
            assert locked is not None
            redeem = builder.registration().redeem(
                link.code, user_id=caller.id, player_profile_ids=[], ctx=make_ctx()
            )
            with raises(DomainError) as raised:
                await wait_for(redeem, _TIMEOUT_SECONDS)

    assert raised.value.code is ErrorCode.WRONG_LINK_KIND


async def _committed_link(
    engine: AsyncEngine, hasher: PasswordHasher, kind: ShareLinkKind
) -> tuple[User, ShareLink]:
    coach = kind is ShareLinkKind.COACH_UNIQUE
    async with AsyncSession(engine, expire_on_commit=False) as session:
        trainer = await create_trainer(session, hasher)
        link = await create_share_link(
            session,
            trainer,
            kind=kind,
            target_email=_EMAIL if coach else None,
            expires_at=START + timedelta(days=7) if coach else None,
        )
    return trainer, link


async def _register(
    engine: AsyncEngine, deps: ServiceDeps, code: str, email: str
) -> ErrorCode | None:
    account = NewAccount(
        email=email,
        password=STRONG_PASSWORD,
        first_name="Nina",
        last_name="Player",
        phone=None,
        timezone="UTC",
    )
    async with AsyncSession(engine, expire_on_commit=False) as session:
        builder = ServiceBuilder(session=session, queue=InMemoryJobQueue(), deps=deps)
        try:
            await builder.registration().register(code, account, make_ctx())
        except DomainError as exc:
            return exc.code
    return None


async def _register_all(
    engine: AsyncEngine, deps: ServiceDeps, code: str, emails: list[str]
) -> list[ErrorCode | None]:
    gate = Semaphore(_PARALLEL)

    async def limited(email: str) -> ErrorCode | None:
        async with gate:
            return await _register(engine, deps, code, email)

    return await gather(*(limited(email) for email in emails))


async def _count(
    engine: AsyncEngine, model: type[CoachProfile | PlayerProfile | TrainerPlayerLink]
) -> int:
    async with AsyncSession(engine) as session:
        return (await session.execute(select(func.count()).select_from(model))).scalar_one()


async def _use_count(engine: AsyncEngine, link_id: UUID) -> int:
    async with AsyncSession(engine) as session:
        statement = select(ShareLink.use_count).where(ShareLink.id == link_id)
        return (await session.execute(statement)).scalar_one()
