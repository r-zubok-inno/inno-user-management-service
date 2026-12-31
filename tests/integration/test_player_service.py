from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import date, timedelta
from typing import cast
from uuid import UUID, uuid4

from pytest import MonkeyPatch, fixture, mark, raises
from pytest_mock import MockerFixture
from redis.exceptions import RedisError
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.errors import DomainError, ErrorCode
from src.core.pagination import PageRequest
from src.core.security import PasswordHasher
from src.models.enums import Gender, LinkStatus, UserStatus
from src.models.identity import User
from src.models.profiles import PlayerProfile, TrainerPlayerLink
from src.repositories.users import UserRepository
from src.services import commitments as commitments_module
from src.services import players as players_module
from src.services.factory import ServiceBuilder
from src.services.players import FieldValue, NewDependent
from src.services.principal_cache import PrincipalCache
from tests.fakes.clock import FrozenClock
from tests.fakes.rsvp import FakeRsvpGateway
from tests.helpers import create_player_profile, create_trainer, create_user, link_player

pytestmark = mark.integration


@fixture
async def parent(db_session: AsyncSession, hasher: PasswordHasher) -> User:
    return await create_user(db_session, hasher, email="parent@example.com")


@fixture
async def trainer(db_session: AsyncSession, hasher: PasswordHasher) -> User:
    return await create_trainer(db_session, hasher)


@fixture
async def linked_parent(
    db_session: AsyncSession, parent: User, trainer: User, clock: FrozenClock
) -> User:
    own = await create_player_profile(db_session, parent)
    await link_player(db_session, trainer, own, linked_at=clock.now())
    return parent


async def test__players__create_links_dependent_to_the_callers_trainers(
    builder: ServiceBuilder, linked_parent: User, trainer: User, clock: FrozenClock
) -> None:
    view = await builder.players().create(
        linked_parent.id, _new(clock, trainer_ids=[trainer.id]), allow_duplicate=False
    )

    assert view.profile.is_dependent
    assert view.profile.owner_user_id == linked_parent.id
    assert [(link.trainer_id, link.business_name, link.status) for link in view.links] == [
        (trainer.id, "Acme Tennis", LinkStatus.ACTIVE)
    ]


@mark.parametrize("age_days", [0, 365 * 19 + 10, -30])
async def test__players__age_outside_1_to_18_is_invalid_age(
    builder: ServiceBuilder, linked_parent: User, clock: FrozenClock, age_days: int
) -> None:
    born = clock.now().date() - timedelta(days=age_days)

    with raises(DomainError) as raised:
        await builder.players().create(
            linked_parent.id, _new(clock, birth_date=born), allow_duplicate=False
        )

    assert raised.value.code is ErrorCode.INVALID_AGE


async def test__players__trainer_not_linked_to_caller_is_not_found(
    builder: ServiceBuilder, linked_parent: User, clock: FrozenClock
) -> None:
    with raises(DomainError) as raised:
        await builder.players().create(
            linked_parent.id, _new(clock, trainer_ids=[uuid4()]), allow_duplicate=False
        )

    assert raised.value.code is ErrorCode.NOT_FOUND


async def test__players__duplicate_name_and_birth_date_needs_allow_duplicate(
    builder: ServiceBuilder, linked_parent: User, clock: FrozenClock
) -> None:
    service = builder.players()
    parent_id = linked_parent.id  # a failed operation rolls back and expires ORM instances
    await service.create(parent_id, _new(clock), allow_duplicate=False)

    with raises(DomainError) as raised:
        await service.create(parent_id, _new(clock, display_name="mia DOE"), allow_duplicate=False)
    second = await service.create(parent_id, _new(clock), allow_duplicate=True)

    assert raised.value.code is ErrorCode.DUPLICATE_PLAYER
    assert second.profile.id is not None


async def test__players__child_login_cannot_create_dependents(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    parent: User,
    hasher: PasswordHasher,
    clock: FrozenClock,
) -> None:
    child = await create_user(db_session, hasher, email="child@example.com", username="kid")
    await create_player_profile(db_session, parent, is_dependent=True, login_user=child)

    with raises(DomainError) as raised:
        await builder.players().create(child.id, _new(clock), allow_duplicate=False)

    assert raised.value.code is ErrorCode.CHILD_FORBIDDEN


async def test__players__foreign_profile_is_not_found(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    linked_parent: User,
    hasher: PasswordHasher,
    clock: FrozenClock,
) -> None:
    other = await create_user(db_session, hasher, email="other@example.com")
    view = await builder.players().create(other.id, _new(clock), allow_duplicate=False)

    with raises(DomainError) as raised:
        await builder.players().get(linked_parent.id, view.profile.id)

    assert raised.value.code is ErrorCode.NOT_FOUND


async def test__players__update_changes_fields_and_revalidates_age(
    builder: ServiceBuilder, linked_parent: User, clock: FrozenClock
) -> None:
    service = builder.players()
    parent_id = linked_parent.id
    created = await service.create(parent_id, _new(clock), allow_duplicate=False)
    player_id = created.profile.id

    updated = await service.update(
        parent_id, player_id, {"token_spend_requires_approval": False, "jersey_number": 7}
    )
    changed = (updated.profile.token_spend_requires_approval, updated.profile.jersey_number)
    with raises(DomainError) as raised:
        await service.update(parent_id, player_id, {"birth_date": date(1990, 1, 1)})

    assert changed == (False, 7)
    assert raised.value.code is ErrorCode.INVALID_AGE


async def test__players__list_is_keyset_paginated(
    builder: ServiceBuilder, linked_parent: User, clock: FrozenClock
) -> None:
    service = builder.players()
    for name in ("A One", "B Two", "C Three"):
        await service.create(
            linked_parent.id, _new(clock, display_name=name), allow_duplicate=False
        )

    first, cursor = await service.list_dependents(
        linked_parent.id, PageRequest(limit=2, after=None)
    )

    assert [view.profile.display_name for view in first] == ["A One", "B Two"]
    assert cursor is not None


async def test__players__delete_is_blocked_by_commitments_then_soft_deletes(
    builder: ServiceBuilder,
    linked_parent: User,
    trainer: User,
    rsvp: FakeRsvpGateway,
    clock: FrozenClock,
) -> None:
    service = builder.players()
    parent_id, trainer_id = linked_parent.id, trainer.id
    created = await service.create(
        parent_id, _new(clock, trainer_ids=[trainer_id]), allow_duplicate=False
    )
    player_id = created.profile.id
    rsvp.blocked.add((player_id, trainer_id))

    with raises(DomainError) as blocked:
        await service.delete(parent_id, player_id)
    rsvp.blocked.clear()
    await service.delete(parent_id, player_id)
    with raises(DomainError) as gone:
        await service.get(parent_id, player_id)

    assert blocked.value.code is ErrorCode.ACTIVE_COMMITMENTS
    assert gone.value.code is ErrorCode.NOT_FOUND


async def test__players__update_ignores_keys_outside_the_allowlist(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    linked_parent: User,
    hasher: PasswordHasher,
    clock: FrozenClock,
) -> None:
    service = builder.players()
    parent_id = linked_parent.id
    other = await create_user(db_session, hasher, email="other@example.com")
    other_id = other.id
    created = await service.create(parent_id, _new(clock), allow_duplicate=False)
    # Not a valid FieldValue on purpose: this simulates route/schema drift.
    forged = cast(
        Mapping[str, FieldValue],
        {"owner_user_id": other_id, "is_dependent": False, "is_active": False, "jersey_number": 9},
    )

    updated = await service.update(parent_id, created.profile.id, forged)

    assert (
        updated.profile.owner_user_id,
        updated.profile.is_dependent,
        updated.profile.is_active,
        updated.profile.jersey_number,
    ) == (parent_id, True, True, 9)


async def test__players__update_to_a_sibling_name_and_birth_date_is_duplicate(
    builder: ServiceBuilder, linked_parent: User, clock: FrozenClock
) -> None:
    service = builder.players()
    parent_id = linked_parent.id
    await service.create(parent_id, _new(clock), allow_duplicate=False)
    other = await service.create(
        parent_id, _new(clock, display_name="Leo Doe"), allow_duplicate=False
    )
    other_id = other.profile.id

    with raises(DomainError) as raised:
        await service.update(parent_id, other_id, {"display_name": "MIA doe"})
    forced = await service.update(
        parent_id, other_id, {"display_name": "MIA doe"}, allow_duplicate=True
    )

    assert raised.value.code is ErrorCode.DUPLICATE_PLAYER
    assert forced.profile.display_name == "MIA doe"


async def test__players__update_that_keeps_name_and_birth_date_is_not_a_duplicate(
    builder: ServiceBuilder, linked_parent: User, clock: FrozenClock
) -> None:
    service = builder.players()
    created = await service.create(linked_parent.id, _new(clock), allow_duplicate=False)

    updated = await service.update(
        linked_parent.id,
        created.profile.id,
        {"display_name": "Mia Doe", "birth_date": created.profile.birth_date, "school": "North"},
    )

    assert updated.profile.school == "North"


async def test__players__delete_checks_all_trainers_in_one_call_outside_a_transaction(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    linked_parent: User,
    trainer: User,
    hasher: PasswordHasher,
    rsvp: FakeRsvpGateway,
    clock: FrozenClock,
) -> None:
    second_trainer = await create_trainer(
        db_session, hasher, email="second@example.com", slug="other"
    )
    service = builder.players()
    parent_id, trainer_ids = linked_parent.id, sorted([trainer.id, second_trainer.id])
    async with db_session.begin():
        own_profile = await db_session.scalar(
            select(PlayerProfile).where(PlayerProfile.owner_user_id == parent_id)
        )
    assert own_profile is not None
    await link_player(
        db_session,
        second_trainer,
        own_profile,
        linked_at=clock.now(),
    )
    created = await service.create(
        parent_id, _new(clock, trainer_ids=trainer_ids), allow_duplicate=False
    )
    player_id = created.profile.id
    in_transaction: list[bool] = []
    rsvp.on_call = lambda: in_transaction.append(db_session.in_transaction())

    await service.delete(parent_id, player_id)

    assert rsvp.calls == [(player_id, tuple(trainer_ids))] * 2
    assert in_transaction == [False, True]


async def test__players__delete_with_a_slow_rsvp_service_is_not_available(
    builder: ServiceBuilder,
    linked_parent: User,
    trainer: User,
    rsvp: FakeRsvpGateway,
    clock: FrozenClock,
    monkeypatch: MonkeyPatch,
) -> None:
    service = builder.players()
    parent_id, trainer_id = linked_parent.id, trainer.id
    created = await service.create(
        parent_id, _new(clock, trainer_ids=[trainer_id]), allow_duplicate=False
    )
    player_id = created.profile.id
    monkeypatch.setattr(commitments_module, "_RSVP_TIMEOUT_SECONDS", 0.01)
    rsvp.delay_seconds = 1.0

    with raises(DomainError) as raised:
        await service.delete(parent_id, player_id)
    still_there = await service.get(parent_id, player_id)

    assert raised.value.code is ErrorCode.NOT_AVAILABLE
    assert still_there.profile.is_active


async def test__players__delete_deactivates_links_and_invalidates_the_child_login(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    linked_parent: User,
    trainer: User,
    hasher: PasswordHasher,
    clock: FrozenClock,
    mocker: MockerFixture,
) -> None:
    invalidate = mocker.patch.object(PrincipalCache, "invalidate")
    parent_id = linked_parent.id
    child = await create_user(db_session, hasher, email="child@example.com", username="kid")
    child_id = child.id
    profile = await create_player_profile(
        db_session, linked_parent, display_name="Kid Doe", is_dependent=True, login_user=child
    )
    player_id = profile.id
    await link_player(db_session, trainer, profile, linked_at=clock.now())

    await builder.players().delete(parent_id, player_id)

    statuses = (
        await db_session.scalars(
            select(TrainerPlayerLink.status).where(TrainerPlayerLink.player_profile_id == player_id)
        )
    ).all()
    assert list(statuses) == [LinkStatus.INACTIVE]
    invalidate.assert_awaited_once_with(child_id)


async def test__players__delete_rechecks_commitments_for_a_link_added_during_the_check(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    parent: User,
    trainer: User,
    hasher: PasswordHasher,
    rsvp: FakeRsvpGateway,
    clock: FrozenClock,
    mocker: MockerFixture,
) -> None:
    parent_id, trainer_id = parent.id, trainer.id
    profile = await create_player_profile(db_session, parent, is_dependent=True)
    player_id = profile.id
    await link_player(db_session, trainer, profile, linked_at=clock.now())
    second = await create_trainer(db_session, hasher, email="second@example.com", slug="other")
    second_id = second.id

    async def _link_once() -> None:
        if not rsvp.calls:
            await link_player(db_session, second, profile, linked_at=clock.now())

    _run_during_unlocked_check(mocker, db_session, rsvp, _link_once)

    await builder.players().delete(parent_id, player_id)

    statuses = await db_session.scalars(
        select(TrainerPlayerLink.status).where(TrainerPlayerLink.player_profile_id == player_id)
    )
    both = tuple(sorted([trainer_id, second_id]))
    assert rsvp.calls == [(player_id, (trainer_id,)), (player_id, both), (player_id, both)]
    assert list(statuses) == [LinkStatus.INACTIVE] * 2


async def test__players__delete_gives_up_when_links_keep_changing(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    parent: User,
    trainer: User,
    hasher: PasswordHasher,
    rsvp: FakeRsvpGateway,
    clock: FrozenClock,
    mocker: MockerFixture,
) -> None:
    parent_id = parent.id
    profile = await create_player_profile(db_session, parent, is_dependent=True)
    player_id = profile.id
    await link_player(db_session, trainer, profile, linked_at=clock.now())
    pending = [
        await create_trainer(db_session, hasher, email=f"t{number}@example.com", slug=f"t{number}")
        for number in range(players_module._DELETE_ATTEMPTS)
    ]

    async def _link_next() -> None:
        await link_player(db_session, pending.pop(), profile, linked_at=clock.now())

    _run_during_unlocked_check(mocker, db_session, rsvp, _link_next)

    with raises(DomainError) as raised:
        await builder.players().delete(parent_id, player_id)
    still_there = await builder.players().get(parent_id, player_id)

    assert raised.value.code is ErrorCode.NOT_AVAILABLE
    assert still_there.profile.is_active
    assert not pending


async def test__players__delete_is_refused_when_the_owner_is_deactivated_during_the_check(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    parent: User,
    trainer: User,
    rsvp: FakeRsvpGateway,
    clock: FrozenClock,
    mocker: MockerFixture,
) -> None:
    parent_id = parent.id
    profile = await create_player_profile(db_session, parent, is_dependent=True)
    player_id = profile.id
    await link_player(db_session, trainer, profile, linked_at=clock.now())

    async def _deactivate_owner() -> None:
        async with db_session.begin():
            await db_session.execute(
                update(User).where(User.id == parent_id).values(status=UserStatus.INACTIVE)
            )

    _run_during_unlocked_check(mocker, db_session, rsvp, _deactivate_owner)

    with raises(DomainError) as raised:
        await builder.players().delete(parent_id, player_id)

    is_active = await db_session.scalar(
        select(PlayerProfile.is_active).where(PlayerProfile.id == player_id)
    )
    assert raised.value.code is ErrorCode.NOT_FOUND
    assert is_active


async def test__players__child_login_cannot_delete_a_dependent(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    parent: User,
    hasher: PasswordHasher,
) -> None:
    child = await create_user(db_session, hasher, email="child@example.com", username="kid")
    profile = await create_player_profile(db_session, parent, is_dependent=True, login_user=child)

    with raises(DomainError) as raised:
        await builder.players().delete(child.id, profile.id)

    assert raised.value.code is ErrorCode.CHILD_FORBIDDEN


async def test__players__duplicate_trainer_ids_make_a_single_link(
    builder: ServiceBuilder, linked_parent: User, trainer: User, clock: FrozenClock
) -> None:
    view = await builder.players().create(
        linked_parent.id, _new(clock, trainer_ids=[trainer.id, trainer.id]), allow_duplicate=False
    )

    assert [link.trainer_id for link in view.links] == [trainer.id]


async def test__players__add_trainer_creates_then_reports_existing_then_reactivates(
    builder: ServiceBuilder, linked_parent: User, trainer: User, clock: FrozenClock
) -> None:
    service = builder.players()
    parent_id, trainer_id = linked_parent.id, trainer.id
    created = await service.create(parent_id, _new(clock), allow_duplicate=False)
    player_id = created.profile.id

    first, first_is_new = await service.add_trainer(parent_id, player_id, trainer_id)
    again, again_is_new = await service.add_trainer(parent_id, player_id, trainer_id)
    await service.remove_trainer(parent_id, player_id, trainer_id)
    back, back_is_new = await service.add_trainer(parent_id, player_id, trainer_id)

    assert (first_is_new, again_is_new, back_is_new) == (True, False, True)
    assert back.status is LinkStatus.ACTIVE
    assert first.trainer_id == again.trainer_id == trainer_id


async def test__players__add_trainer_restores_a_link_the_trainer_ended(
    builder: ServiceBuilder, linked_parent: User, trainer: User, clock: FrozenClock
) -> None:
    service = builder.players()
    parent_id, trainer_id = linked_parent.id, trainer.id
    created = await service.create(
        parent_id, _new(clock, trainer_ids=[trainer_id]), allow_duplicate=False
    )
    player_id = created.profile.id
    await builder.trainer_players().end_link(trainer_id=trainer_id, player_profile_id=player_id)

    link, is_new = await service.add_trainer(parent_id, player_id, trainer_id)

    assert is_new
    assert link.status is LinkStatus.ACTIVE


@mark.parametrize("status", [UserStatus.INACTIVE, None])
async def test__players__add_trainer_needs_an_active_trainer_linked_to_the_parent(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    linked_parent: User,
    hasher: PasswordHasher,
    clock: FrozenClock,
    status: UserStatus | None,
) -> None:
    parent_id = linked_parent.id
    other = await create_trainer(
        db_session,
        hasher,
        email="other@example.com",
        slug="other",
        status=status or UserStatus.ACTIVE,
    )
    other_id = other.id
    if status is not None:  # linked to the parent but no longer active
        own = await builder.players().create(parent_id, _new(clock), allow_duplicate=False)
        async with db_session.begin():
            own_profile = await db_session.scalar(
                select(PlayerProfile).where(
                    PlayerProfile.owner_user_id == parent_id,
                    PlayerProfile.is_dependent.is_(False),
                )
            )
        assert own_profile is not None
        await link_player(db_session, other, own_profile, linked_at=clock.now())
        player_id = own.profile.id
    else:
        created = await builder.players().create(parent_id, _new(clock), allow_duplicate=False)
        player_id = created.profile.id

    with raises(DomainError) as raised:
        await builder.players().add_trainer(parent_id, player_id, other_id)

    assert raised.value.code is ErrorCode.NOT_FOUND


async def test__players__add_trainer_refuses_a_trainer_that_cannot_be_locked_as_active(
    builder: ServiceBuilder,
    linked_parent: User,
    trainer: User,
    clock: FrozenClock,
    mocker: MockerFixture,
) -> None:
    service = builder.players()
    parent_id, trainer_id = linked_parent.id, trainer.id
    created = await service.create(parent_id, _new(clock), allow_duplicate=False)
    player_id = created.profile.id
    mocker.patch.object(UserRepository, "lock_active_trainer_for_share", return_value=False)

    with raises(DomainError) as raised:
        await service.add_trainer(parent_id, player_id, trainer_id)
    unchanged = await service.get(parent_id, player_id)

    assert raised.value.code is ErrorCode.NOT_FOUND
    assert unchanged.links == []


async def test__players__add_trainer_is_refused_for_an_inactive_parent(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    linked_parent: User,
    trainer: User,
    clock: FrozenClock,
) -> None:
    service = builder.players()
    parent_id, trainer_id = linked_parent.id, trainer.id
    created = await service.create(parent_id, _new(clock), allow_duplicate=False)
    player_id = created.profile.id
    async with db_session.begin():
        await db_session.execute(
            update(User).where(User.id == parent_id).values(status=UserStatus.DELETED)
        )

    with raises(DomainError) as raised:
        await service.add_trainer(parent_id, player_id, trainer_id)

    assert raised.value.code is ErrorCode.NOT_FOUND


async def test__players__remove_trainer_blocked_by_commitments_and_unknown_link_is_404(
    builder: ServiceBuilder,
    linked_parent: User,
    trainer: User,
    rsvp: FakeRsvpGateway,
    clock: FrozenClock,
) -> None:
    service = builder.players()
    parent_id, trainer_id = linked_parent.id, trainer.id
    created = await service.create(
        parent_id, _new(clock, trainer_ids=[trainer_id]), allow_duplicate=False
    )
    player_id = created.profile.id
    rsvp.blocked.add((player_id, trainer_id))

    with raises(DomainError) as blocked:
        await service.remove_trainer(parent_id, player_id, trainer_id)
    with raises(DomainError) as unknown:
        await service.remove_trainer(parent_id, player_id, uuid4())
    unchanged = await service.get(parent_id, player_id)

    assert blocked.value.code is ErrorCode.ACTIVE_COMMITMENTS
    assert unknown.value.code is ErrorCode.NOT_FOUND
    assert [link.status for link in unchanged.links] == [LinkStatus.ACTIVE]


async def test__players__remove_trainer_checks_commitments_outside_a_transaction(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    linked_parent: User,
    trainer: User,
    rsvp: FakeRsvpGateway,
    clock: FrozenClock,
) -> None:
    service = builder.players()
    parent_id, trainer_id = linked_parent.id, trainer.id
    created = await service.create(
        parent_id, _new(clock, trainer_ids=[trainer_id]), allow_duplicate=False
    )
    player_id = created.profile.id
    in_transaction: list[bool] = []
    rsvp.on_call = lambda: in_transaction.append(db_session.in_transaction())

    await service.remove_trainer(parent_id, player_id, trainer_id)

    assert rsvp.calls == [(player_id, (trainer_id,))] * 2
    assert in_transaction == [False, True]


async def test__players__trainer_link_changes_invalidate_the_child_login(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    linked_parent: User,
    trainer: User,
    hasher: PasswordHasher,
    mocker: MockerFixture,
) -> None:
    invalidate = mocker.patch.object(PrincipalCache, "invalidate")
    parent_id, trainer_id = linked_parent.id, trainer.id
    child = await create_user(db_session, hasher, email="child@example.com", username="kid")
    child_id = child.id
    profile = await create_player_profile(
        db_session, linked_parent, display_name="Kid Doe", is_dependent=True, login_user=child
    )
    player_id = profile.id

    await builder.players().add_trainer(parent_id, player_id, trainer_id)
    await builder.players().remove_trainer(parent_id, player_id, trainer_id)

    assert invalidate.await_args_list == [mocker.call(child_id)] * 2


async def test__players__reactivating_a_link_refreshes_linked_at(
    builder: ServiceBuilder, linked_parent: User, trainer: User, clock: FrozenClock
) -> None:
    service = builder.players()
    parent_id, trainer_id = linked_parent.id, trainer.id
    created = await service.create(
        parent_id, _new(clock, trainer_ids=[trainer_id]), allow_duplicate=False
    )
    player_id = created.profile.id
    first_linked_at = clock.now()
    await service.remove_trainer(parent_id, player_id, trainer_id)
    clock.advance(timedelta(days=1))

    restored, _ = await service.add_trainer(parent_id, player_id, trainer_id)

    assert restored.linked_at == first_linked_at + timedelta(days=1)


async def test__players__trainer_link_changes_survive_a_redis_failure(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    linked_parent: User,
    trainer: User,
    hasher: PasswordHasher,
    mocker: MockerFixture,
) -> None:
    redis_error = RedisError("unavailable")
    invalidate = mocker.patch.object(
        PrincipalCache,
        "invalidate",
        side_effect=redis_error,
    )
    service = builder.players()
    parent_id, trainer_id = linked_parent.id, trainer.id
    child = await create_user(db_session, hasher, email="child@example.com", username="kid")
    profile = await create_player_profile(
        db_session, linked_parent, display_name="Kid Doe", is_dependent=True, login_user=child
    )
    player_id = profile.id

    added, is_new = await service.add_trainer(parent_id, player_id, trainer_id)
    await service.remove_trainer(parent_id, player_id, trainer_id)
    after = await service.get(parent_id, player_id)

    assert (is_new, added.status) == (True, LinkStatus.ACTIVE)
    assert [link.status for link in after.links] == [LinkStatus.INACTIVE]
    assert invalidate.await_count == 2


async def test__players__remove_trainer_succeeds_when_a_concurrent_unlink_wins(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    linked_parent: User,
    trainer: User,
    rsvp: FakeRsvpGateway,
    clock: FrozenClock,
    mocker: MockerFixture,
) -> None:
    service = builder.players()
    parent_id, trainer_id = linked_parent.id, trainer.id
    created = await service.create(
        parent_id, _new(clock, trainer_ids=[trainer_id]), allow_duplicate=False
    )
    player_id = created.profile.id

    # The RSVP call sits between the two transactions, so the other unlink lands there.
    async def _unlink_meanwhile(
        *, player_profile_id: UUID, trainer_ids: Sequence[UUID]
    ) -> list[UUID]:
        async with db_session.begin():
            await db_session.execute(
                update(TrainerPlayerLink)
                .where(TrainerPlayerLink.player_profile_id == player_profile_id)
                .values(status=LinkStatus.INACTIVE)
            )
        return []

    commitments_check = mocker.patch.object(
        rsvp,
        "future_paid_commitment_ids",
        side_effect=_unlink_meanwhile,
    )

    await service.remove_trainer(parent_id, player_id, trainer_id)
    after = await service.get(parent_id, player_id)

    commitments_check.assert_awaited_once()
    assert [link.status for link in after.links] == [LinkStatus.INACTIVE]


def _new(
    clock: FrozenClock,
    *,
    display_name: str = "Mia Doe",
    birth_date: date | None = None,
    trainer_ids: Sequence[UUID] = (),
) -> NewDependent:
    return NewDependent(
        display_name=display_name,
        birth_date=birth_date or clock.now().date() - timedelta(days=365 * 10 + 3),
        gender=Gender.FEMALE,
        school=None,
        jersey_number=None,
        emergency_contact=None,
        trainer_ids=trainer_ids,
        token_spend_requires_approval=True,
    )


def _run_during_unlocked_check(
    mocker: MockerFixture,
    session: AsyncSession,
    rsvp: FakeRsvpGateway,
    action: Callable[[], Awaitable[None]],
) -> None:
    """Runs `action` in the commitment checks made between the two transactions of `delete`."""
    original = rsvp.future_paid_commitment_ids

    async def _interleaved(*, player_profile_id: UUID, trainer_ids: Sequence[UUID]) -> object:
        if not session.in_transaction():
            await action()
        return await original(player_profile_id=player_profile_id, trainer_ids=trainer_ids)

    mocker.patch.object(rsvp, "future_paid_commitment_ids", _interleaved)


async def test__players__add_trainer_reports_existing_link_without_a_parent_link(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    trainer: User,
    hasher: PasswordHasher,
    clock: FrozenClock,
) -> None:
    parent = await create_user(db_session, hasher, email="unlinked@example.com")
    child = await create_player_profile(db_session, parent, is_dependent=True)
    await link_player(db_session, trainer, child, linked_at=clock.now())
    parent_id, player_id, trainer_id = parent.id, child.id, trainer.id

    link, is_new = await builder.players().add_trainer(parent_id, player_id, trainer_id)

    assert (link.trainer_id, is_new) == (trainer_id, False)


async def test__players__add_trainer_does_not_restore_an_ended_link_without_a_parent_link(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    trainer: User,
    hasher: PasswordHasher,
    clock: FrozenClock,
) -> None:
    parent = await create_user(db_session, hasher, email="unlinked@example.com")
    child = await create_player_profile(db_session, parent, is_dependent=True)
    await link_player(db_session, trainer, child, linked_at=clock.now())
    parent_id, player_id, trainer_id = parent.id, child.id, trainer.id
    await builder.trainer_players().end_link(trainer_id=trainer_id, player_profile_id=player_id)

    with raises(DomainError) as raised:
        await builder.players().add_trainer(parent_id, player_id, trainer_id)

    assert raised.value.code is ErrorCode.NOT_FOUND
