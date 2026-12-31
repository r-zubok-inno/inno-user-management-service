from datetime import time
from uuid import UUID

from pytest import mark, raises
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.availability import Window
from src.core.errors import DomainError, ErrorCode
from src.core.security import PasswordHasher
from src.models.enums import Role, UserStatus
from src.models.identity import Profile, User
from src.models.profiles import AvailabilityWindow
from src.services.factory import ServiceBuilder
from tests.fakes.clock import FrozenClock
from tests.helpers import (
    create_admin,
    create_coach,
    create_player_profile,
    create_trainer,
    create_user,
    link_player,
    make_ctx,
    read,
)

pytestmark = mark.integration

_MON_MORNING = Window(0, time(9, 0), time(11, 0))
_MON_EVENING = Window(0, time(18, 0), time(20, 0))


async def test__availability__replace_is_a_full_idempotent_replacement(
    db_session: AsyncSession, builder: ServiceBuilder, hasher: PasswordHasher
) -> None:
    player = await create_user(db_session, hasher, email="p@example.com")
    await create_player_profile(db_session, player)
    service = builder.availability()

    first = await service.replace_own(player.id, Role.PLAYER, [_MON_MORNING, _MON_EVENING])
    again = await service.replace_own(player.id, Role.PLAYER, [_MON_MORNING, _MON_EVENING])
    cleared = await service.replace_own(player.id, Role.PLAYER, [])

    assert [(w.start_time, w.end_time) for w in first.windows] == [
        (time(9), time(11)),
        (time(18), time(20)),
    ]
    assert [(w.start_time, w.end_time) for w in again.windows] == [
        (time(9), time(11)),
        (time(18), time(20)),
    ]
    assert cleared.windows == [] and first.timezone == "UTC"


async def test__availability__overlapping_request_is_rejected_before_the_database(
    db_session: AsyncSession, builder: ServiceBuilder, hasher: PasswordHasher
) -> None:
    player = await create_user(db_session, hasher, email="p@example.com")
    await create_player_profile(db_session, player)

    with raises(DomainError) as raised:
        await builder.availability().replace_own(
            player.id, Role.PLAYER, [_MON_MORNING, Window(0, time(10, 0), time(12, 0))]
        )

    assert raised.value.code is ErrorCode.OVERLAPPING_WINDOWS


async def test__availability__coach_times_follow_the_user_and_trainer_reads_them(
    db_session: AsyncSession, builder: ServiceBuilder, hasher: PasswordHasher
) -> None:
    trainer = await create_trainer(db_session, hasher)
    other = await create_trainer(db_session, hasher, email="o@example.com", slug="o")
    coach, coach_row = await create_coach(db_session, hasher, trainer)
    service = builder.availability()
    await service.replace_own(coach.id, Role.COACH, [_MON_MORNING])

    seen = await service.get_for_trainer_coach(trainer.id, coach_row.id)
    with raises(DomainError) as foreign:
        await service.get_for_trainer_coach(other.id, coach_row.id)

    assert len(seen.windows) == 1
    assert foreign.value.code is ErrorCode.NOT_FOUND


async def test__availability__trainer_reads_only_actively_linked_players_and_parent_owns_dependents(
    db_session: AsyncSession, builder: ServiceBuilder, hasher: PasswordHasher, clock: FrozenClock
) -> None:
    trainer = await create_trainer(db_session, hasher)
    other = await create_trainer(db_session, hasher, email="o@example.com", slug="o")
    parent = await create_user(db_session, hasher, email="parent@example.com")
    stranger = await create_user(db_session, hasher, email="s@example.com")
    kid = await create_player_profile(db_session, parent, display_name="Kid", is_dependent=True)
    await link_player(db_session, trainer, kid, linked_at=clock.now())
    service = builder.availability()
    # A rolled-back service call expires ORM objects, so read the ids first.
    ids = (parent.id, stranger.id, kid.id, trainer.id, other.id)
    parent_id, stranger_id, kid_id, trainer_id, other_id = ids

    await service.replace_dependent(parent_id, kid_id, [_MON_MORNING])
    seen = await service.get_for_trainer_player(trainer_id, kid_id)
    with raises(DomainError) as other_tenant:
        await service.get_for_trainer_player(other_id, kid_id)
    with raises(DomainError) as not_owner:
        await service.replace_dependent(stranger_id, kid_id, [_MON_MORNING])

    assert len(seen.windows) == 1
    assert other_tenant.value.code is ErrorCode.NOT_FOUND
    assert not_owner.value.code is ErrorCode.NOT_FOUND


async def test__availability__former_trainer_cannot_read_a_deactivated_coach(
    db_session: AsyncSession, builder: ServiceBuilder, hasher: PasswordHasher
) -> None:
    trainer = await create_trainer(db_session, hasher)
    coach, coach_row = await create_coach(db_session, hasher, trainer, is_active=False)
    service = builder.availability()
    await service.replace_own(coach.id, Role.COACH, [_MON_MORNING])

    with raises(DomainError) as raised:
        await service.get_for_trainer_coach(trainer.id, coach_row.id)

    assert raised.value.code is ErrorCode.NOT_FOUND


async def test__availability__child_week_is_reported_in_the_owner_timezone(
    db_session: AsyncSession, builder: ServiceBuilder, hasher: PasswordHasher
) -> None:
    parent = await create_user(db_session, hasher, email="parent@example.com")
    child = await create_user(db_session, hasher, email="kid@example.com")
    kid = await create_player_profile(db_session, parent, is_dependent=True, login_user=child)
    await _set_timezone(db_session, parent, "Europe/Minsk")
    service = builder.availability()

    own = await service.replace_own(child.id, Role.PLAYER, [_MON_MORNING])
    seen_by_parent = await service.get_dependent(parent.id, kid.id)

    assert own.timezone == seen_by_parent.timezone == "Europe/Minsk"
    assert [w.id for w in own.windows] == [w.id for w in seen_by_parent.windows]


async def test__availability__inactive_account_cannot_replace_its_week(
    db_session: AsyncSession, builder: ServiceBuilder, hasher: PasswordHasher
) -> None:
    player = await create_user(db_session, hasher, status=UserStatus.INACTIVE)
    await create_player_profile(db_session, player)

    with raises(DomainError) as raised:
        await builder.availability().replace_own(player.id, Role.PLAYER, [_MON_MORNING])

    assert raised.value.code is ErrorCode.NOT_FOUND


async def test__availability__trainer_loses_the_week_when_the_link_ends(
    db_session: AsyncSession, builder: ServiceBuilder, hasher: PasswordHasher, clock: FrozenClock
) -> None:
    trainer = await create_trainer(db_session, hasher)
    player = await create_user(db_session, hasher, email="p@example.com")
    profile = await create_player_profile(db_session, player)
    await link_player(db_session, trainer, profile, linked_at=clock.now())
    trainer_id, profile_id = trainer.id, profile.id
    service = builder.availability()
    await service.replace_own(player.id, Role.PLAYER, [_MON_MORNING])
    seen_while_linked = await service.get_for_trainer_player(trainer_id, profile_id)

    await builder.trainer_players().end_link(trainer_id=trainer_id, player_profile_id=profile_id)
    with raises(DomainError) as raised:
        await service.get_for_trainer_player(trainer_id, profile_id)

    assert len(seen_while_linked.windows) == 1
    assert raised.value.code is ErrorCode.NOT_FOUND


async def test__availability__erasing_a_parent_deletes_own_and_dependent_weeks_only(
    db_session: AsyncSession, builder: ServiceBuilder, hasher: PasswordHasher
) -> None:
    admin = await create_admin(db_session, hasher)
    trainer = await create_trainer(db_session, hasher)
    parent = await create_user(db_session, hasher, email="parent@example.com")
    child = await create_user(db_session, hasher, email="kid@example.com")
    await create_player_profile(db_session, parent)
    kid = await create_player_profile(
        db_session, parent, display_name="Kid", is_dependent=True, login_user=child
    )
    sibling = await create_player_profile(
        db_session, parent, display_name="Sibling", is_dependent=True
    )
    bystander = await create_user(db_session, hasher, email="b@example.com")
    bystander_profile = await create_player_profile(db_session, bystander)
    coach, _ = await create_coach(db_session, hasher, trainer)
    service = builder.availability()
    await service.replace_own(parent.id, Role.PLAYER, [_MON_MORNING])
    await service.replace_dependent(parent.id, kid.id, [_MON_MORNING])
    await service.replace_dependent(parent.id, sibling.id, [_MON_MORNING])
    await service.replace_own(bystander.id, Role.PLAYER, [_MON_MORNING])
    await service.replace_own(coach.id, Role.COACH, [_MON_MORNING])
    kept = {bystander_profile.id, coach.id}

    await builder.admin().erase(admin_id=admin.id, user_id=parent.id, reason=None, ctx=make_ctx())

    assert await read(db_session, _window_subjects) == kept


async def test__availability__erasing_a_coach_deletes_that_coach_week_only(
    db_session: AsyncSession, builder: ServiceBuilder, hasher: PasswordHasher
) -> None:
    admin = await create_admin(db_session, hasher)
    trainer = await create_trainer(db_session, hasher)
    coach, _ = await create_coach(db_session, hasher, trainer)
    other_coach, _ = await create_coach(db_session, hasher, trainer, email="other@example.com")
    player = await create_user(db_session, hasher, email="p@example.com")
    profile = await create_player_profile(db_session, player)
    service = builder.availability()
    await service.replace_own(coach.id, Role.COACH, [_MON_MORNING])
    await service.replace_own(other_coach.id, Role.COACH, [_MON_MORNING])
    await service.replace_own(player.id, Role.PLAYER, [_MON_MORNING])
    kept = {other_coach.id, profile.id}

    await builder.admin().erase(admin_id=admin.id, user_id=coach.id, reason=None, ctx=make_ctx())

    assert await read(db_session, _window_subjects) == kept


async def _set_timezone(session: AsyncSession, user: User, timezone: str) -> None:
    async with session.begin():
        await session.execute(
            update(Profile).where(Profile.user_id == user.id).values(timezone=timezone)
        )


async def _window_subjects(session: AsyncSession) -> set[UUID]:
    return set((await session.execute(select(AvailabilityWindow.subject_id))).scalars())
