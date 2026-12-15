from collections.abc import Sequence
from datetime import date, timedelta
from uuid import UUID, uuid4

from pytest import fixture, mark, raises
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.errors import DomainError, ErrorCode
from src.core.pagination import PageRequest
from src.core.security import PasswordHasher
from src.models.enums import Gender, LinkStatus
from src.models.identity import User
from src.services.factory import ServiceBuilder
from src.services.players import NewDependent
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
