from collections.abc import Sequence
from dataclasses import replace
from uuid import UUID, uuid4

from fakeredis import FakeAsyncRedis
from pytest import fixture, mark, raises
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.config import Settings
from src.core.errors import DomainError, ErrorCode
from src.core.security import PasswordHasher
from src.models.audit import AuditLog
from src.models.enums import LinkStatus, Role
from src.models.identity import User
from src.models.profiles import PlayerProfile, TrainerPlayerLink
from src.services.factory import ServiceBuilder, ServiceDeps
from src.services.principal_cache import PrincipalCache, PrincipalState
from tests.fakes.clock import FrozenClock
from tests.fakes.queue import InMemoryJobQueue
from tests.fakes.rsvp import FakeRsvpGateway
from tests.helpers import (
    create_player_profile,
    create_trainer,
    create_user,
    link_player,
    read,
)

pytestmark = mark.integration


@fixture
async def trainer(db_session: AsyncSession, hasher: PasswordHasher) -> User:
    return await create_trainer(db_session, hasher)


@fixture
async def other_trainer(db_session: AsyncSession, hasher: PasswordHasher) -> User:
    return await create_trainer(db_session, hasher, email="t2@example.com", slug="other")


@fixture
async def parent(db_session: AsyncSession, hasher: PasswordHasher) -> User:
    return await create_user(db_session, hasher, email="parent@example.com")


@fixture
async def kid(db_session: AsyncSession, parent: User) -> PlayerProfile:
    return await create_player_profile(db_session, parent, display_name="Kid", is_dependent=True)


@fixture
def service_deps_cache(redis: FakeAsyncRedis, settings: Settings) -> PrincipalCache:
    return PrincipalCache(redis, ttl_seconds=settings.principal_cache_ttl_seconds)


async def test__end_link__deactivates_only_this_trainers_link_and_audits(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    trainer: User,
    other_trainer: User,
    kid: PlayerProfile,
    clock: FrozenClock,
) -> None:
    await link_player(db_session, trainer, kid, linked_at=clock.now())
    await link_player(db_session, other_trainer, kid, linked_at=clock.now())
    trainer_id, other_id, kid_id = trainer.id, other_trainer.id, kid.id

    await builder.trainer_players().end_link(trainer_id=trainer_id, player_profile_id=kid_id)

    async def query(session: AsyncSession) -> tuple[dict[object, LinkStatus], list[AuditLog]]:
        links = (await session.execute(select(TrainerPlayerLink))).scalars().all()
        audits = (await session.execute(select(AuditLog))).scalars().all()
        return {link.trainer_id: link.status for link in links}, list(audits)

    statuses, audits = await read(db_session, query)
    assert statuses == {trainer_id: LinkStatus.INACTIVE, other_id: LinkStatus.ACTIVE}
    assert [(a.action, a.actor_user_id, a.target_id, a.metadata_) for a in audits] == [
        (
            "trainer_link.ended",
            trainer_id,
            kid_id,
            {
                "initiator": "trainer",
                "actor_role": Role.TRAINER.value,
                "trainer_id": str(trainer_id),
            },
        )
    ]


async def test__end_link__unknown_or_foreign_profile_is_not_found(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    trainer: User,
    other_trainer: User,
    kid: PlayerProfile,
    clock: FrozenClock,
) -> None:
    await link_player(db_session, other_trainer, kid, linked_at=clock.now())
    trainer_id, kid_id = trainer.id, kid.id

    with raises(DomainError) as foreign:
        await builder.trainer_players().end_link(trainer_id=trainer_id, player_profile_id=kid_id)
    with raises(DomainError) as unknown:
        await builder.trainer_players().end_link(trainer_id=trainer_id, player_profile_id=uuid4())

    assert foreign.value.code is ErrorCode.NOT_FOUND
    assert unknown.value.code is ErrorCode.NOT_FOUND


async def test__end_link__already_inactive_is_idempotent_and_writes_nothing(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    trainer: User,
    kid: PlayerProfile,
    rsvp: FakeRsvpGateway,
    clock: FrozenClock,
) -> None:
    await link_player(db_session, trainer, kid, status=LinkStatus.INACTIVE, linked_at=clock.now())

    await builder.trainer_players().end_link(trainer_id=trainer.id, player_profile_id=kid.id)

    async def audit_count(session: AsyncSession) -> int:
        return len((await session.execute(select(AuditLog))).scalars().all())

    assert await read(db_session, audit_count) == 0
    assert rsvp.calls == []


async def test__end_link__future_paid_rsvp_blocks_and_changes_nothing(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    trainer: User,
    kid: PlayerProfile,
    rsvp: FakeRsvpGateway,
    clock: FrozenClock,
) -> None:
    await link_player(db_session, trainer, kid, linked_at=clock.now())
    rsvp.blocked.add((kid.id, trainer.id))
    trainer_id, kid_id = trainer.id, kid.id

    with raises(DomainError) as raised:
        await builder.trainer_players().end_link(trainer_id=trainer_id, player_profile_id=kid_id)

    async def statuses(session: AsyncSession) -> list[LinkStatus]:
        return list((await session.execute(select(TrainerPlayerLink.status))).scalars())

    assert raised.value.code is ErrorCode.ACTIVE_COMMITMENTS
    assert await read(db_session, statuses) == [LinkStatus.ACTIVE]
    assert rsvp.calls == [(kid_id, (trainer_id,))]


async def test__end_link__invalidates_principal_cache_of_owner_and_child_login(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    hasher: PasswordHasher,
    trainer: User,
    parent: User,
    clock: FrozenClock,
    service_deps_cache: PrincipalCache,
) -> None:
    child = await create_user(db_session, hasher, email="child@example.com", username="kid1")
    profile = await create_player_profile(db_session, parent, is_dependent=True, login_user=child)
    await link_player(db_session, trainer, profile, linked_at=clock.now())
    state = PrincipalState(
        role=Role.PLAYER,
        status=child.status,
        must_change_password=False,
        email_verified=False,
        context_valid=True,
    )
    generations = {}
    for user in (parent, child):
        generations[user.id] = await service_deps_cache.generation(user.id)
        await service_deps_cache.set(user.id, trainer.id, state, generation=generations[user.id])
    owner_id, child_id = parent.id, child.id

    await builder.trainer_players().end_link(trainer_id=trainer.id, player_profile_id=profile.id)

    assert await service_deps_cache.get(owner_id, trainer.id) is None
    assert await service_deps_cache.get(child_id, trainer.id) is None


async def test__end_link__impersonated_call_records_act_user_in_audit(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    trainer: User,
    kid: PlayerProfile,
    clock: FrozenClock,
) -> None:
    await link_player(db_session, trainer, kid, linked_at=clock.now())
    trainer_id, kid_id, admin_id = trainer.id, kid.id, uuid4()

    await builder.trainer_players().end_link(
        trainer_id=trainer_id, player_profile_id=kid_id, act_user_id=admin_id
    )

    async def query(session: AsyncSession) -> list[tuple[UUID | None, UUID | None]]:
        rows = (await session.execute(select(AuditLog))).scalars().all()
        return [(row.actor_user_id, row.act_user_id) for row in rows]

    assert await read(db_session, query) == [(trainer_id, admin_id)]


async def test__end_link__lost_race_with_other_unlink_returns_without_second_audit(
    db_session: AsyncSession,
    job_queue: InMemoryJobQueue,
    service_deps: ServiceDeps,
    trainer: User,
    kid: PlayerProfile,
    clock: FrozenClock,
) -> None:
    await link_player(db_session, trainer, kid, linked_at=clock.now())
    trainer_id, kid_id = trainer.id, kid.id

    class _RacingRsvp:
        """Another request ends the link while the RSVP call is in flight (no transaction open)."""

        async def future_paid_commitment_ids(
            self, *, player_profile_id: UUID, trainer_ids: Sequence[UUID]
        ) -> Sequence[UUID]:
            async with db_session.begin():
                await db_session.execute(
                    update(TrainerPlayerLink).values(status=LinkStatus.INACTIVE)
                )
            return []

    racing_builder = ServiceBuilder(
        session=db_session, queue=job_queue, deps=replace(service_deps, rsvp=_RacingRsvp())
    )

    await racing_builder.trainer_players().end_link(trainer_id=trainer_id, player_profile_id=kid_id)

    async def query(session: AsyncSession) -> tuple[list[LinkStatus], int]:
        statuses = list((await session.execute(select(TrainerPlayerLink.status))).scalars())
        audits = len((await session.execute(select(AuditLog))).scalars().all())
        return statuses, audits

    assert await read(db_session, query) == ([LinkStatus.INACTIVE], 0)
