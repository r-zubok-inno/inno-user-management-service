from collections.abc import Awaitable

from pytest import mark
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.security import PasswordHasher
from src.models.enums import LinkStatus, Role, ShareLinkKind, UserStatus
from src.repositories.tenancy import TenancyRepository, TrainerOccupancy
from src.services.tenancy import TenantContextService
from tests.fakes.clock import FrozenClock
from tests.helpers import (
    at,
    create_coach,
    create_player_profile,
    create_share_link,
    create_trainer,
    create_user,
    link_player,
    read,
)

pytestmark = mark.integration


def _service(session: AsyncSession) -> TenantContextService:
    return TenantContextService(TenancyRepository(session))


async def test__tenancy__player_default_is_most_recently_linked_active_trainer(
    db_session: AsyncSession, hasher: PasswordHasher, clock: FrozenClock
) -> None:
    old = await create_trainer(db_session, hasher, email="old@example.com", slug="old")
    new = await create_trainer(db_session, hasher, email="new@example.com", slug="new")
    player = await create_user(db_session, hasher, email="p@example.com")
    own = await create_player_profile(db_session, player)
    await link_player(db_session, old, own, linked_at=at(clock.now(), days=-2))
    await link_player(db_session, new, own, linked_at=at(clock.now(), days=-1))

    default = await read(db_session, lambda _: _service(db_session).default_trainer_id(player))

    assert default == new.id


async def test__tenancy__inactive_link_and_inactive_trainer_give_no_context(
    db_session: AsyncSession, hasher: PasswordHasher, clock: FrozenClock
) -> None:
    gone = await create_trainer(db_session, hasher, email="a@example.com", slug="a")
    paused = await create_trainer(
        db_session, hasher, email="b@example.com", slug="b", status=UserStatus.INACTIVE
    )
    player = await create_user(db_session, hasher, email="p@example.com")
    own = await create_player_profile(db_session, player)
    await link_player(db_session, gone, own, status=LinkStatus.INACTIVE, linked_at=clock.now())
    await link_player(db_session, paused, own, linked_at=clock.now())
    service = _service(db_session)

    result = await read(
        db_session,
        lambda _: _all(
            service.default_trainer_id(player),
            service.is_valid(player, gone.id),
            service.is_valid(player, paused.id),
        ),
    )

    assert result == [None, False, False]


async def test__tenancy__dependent_links_do_not_give_the_parent_a_context(
    db_session: AsyncSession, hasher: PasswordHasher, clock: FrozenClock
) -> None:
    trainer = await create_trainer(db_session, hasher)
    parent = await create_user(db_session, hasher, email="parent@example.com")
    await create_player_profile(db_session, parent)  # own profile, not linked
    child_profile = await create_player_profile(
        db_session, parent, display_name="Kid", is_dependent=True
    )
    await link_player(db_session, trainer, child_profile, linked_at=clock.now())
    service = _service(db_session)

    valid = await read(db_session, lambda _: service.is_valid(parent, trainer.id))

    assert valid is False


async def test__tenancy__child_login_is_valid_only_for_its_own_profile_links(
    db_session: AsyncSession, hasher: PasswordHasher, clock: FrozenClock
) -> None:
    trainer_a = await create_trainer(db_session, hasher, email="a@example.com", slug="a")
    trainer_b = await create_trainer(db_session, hasher, email="b@example.com", slug="b")
    parent = await create_user(db_session, hasher, email="parent@example.com")
    child = await create_user(db_session, hasher, email="child@example.com", username="kid")
    kid = await create_player_profile(
        db_session, parent, display_name="Kid", is_dependent=True, login_user=child
    )
    sibling = await create_player_profile(db_session, parent, display_name="Sib", is_dependent=True)
    await link_player(db_session, trainer_a, kid, linked_at=clock.now())
    await link_player(db_session, trainer_b, sibling, linked_at=clock.now())
    service = _service(db_session)

    result = await read(
        db_session,
        lambda _: _all(
            service.is_valid(child, trainer_a.id), service.is_valid(child, trainer_b.id)
        ),
    )

    assert result == [True, False]


async def test__tenancy__coach_context_follows_the_active_coach_row(
    db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    trainer = await create_trainer(db_session, hasher)
    coach, _ = await create_coach(db_session, hasher, trainer)
    benched, _ = await create_coach(
        db_session, hasher, trainer, email="benched@example.com", is_active=False
    )
    service = _service(db_session)

    result = await read(
        db_session,
        lambda _: _all(
            service.default_trainer_id(coach),
            service.is_valid(coach, trainer.id),
            service.default_trainer_id(benched),
            service.is_valid(benched, trainer.id),
        ),
    )

    assert result == [trainer.id, True, None, False]


async def test__tenancy__trainer_admin_and_null_tenant_rules(
    db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    trainer = await create_trainer(db_session, hasher)
    admin = await create_user(db_session, hasher, email="admin@example.com", role=Role.SUPER_ADMIN)
    player = await create_user(db_session, hasher, email="p@example.com")
    service = _service(db_session)

    result = await read(
        db_session,
        lambda _: _all(
            service.default_trainer_id(trainer),
            service.default_trainer_id(admin),
            service.is_valid(trainer, trainer.id),
            service.is_valid(trainer, None),
            service.is_valid(admin, trainer.id),
            service.is_valid(admin, None),
            service.is_valid(player, None),
        ),
    )

    assert result == [trainer.id, None, True, False, False, True, True]


async def _all[T](*calls: Awaitable[T]) -> list[T]:
    return [await call for call in calls]


async def test__trainer_occupancy__counts_active_links_coaches_and_redeemable_share_links(
    db_session: AsyncSession, hasher: PasswordHasher, clock: FrozenClock
) -> None:
    trainer = await create_trainer(db_session, hasher)
    parent = await create_user(db_session, hasher, email="parent@example.com")
    first = await create_player_profile(db_session, parent, display_name="A", is_dependent=True)
    second = await create_player_profile(db_session, parent, display_name="B", is_dependent=True)
    await link_player(db_session, trainer, first, linked_at=clock.now())
    await link_player(
        db_session, trainer, second, status=LinkStatus.INACTIVE, linked_at=clock.now()
    )
    await create_coach(db_session, hasher, trainer)
    await create_coach(db_session, hasher, trainer, email="old@example.com", is_active=False)
    await create_share_link(db_session, trainer)  # static, redeemable
    await create_share_link(db_session, trainer, is_active=False)
    await create_share_link(
        db_session, trainer, kind=ShareLinkKind.COACH_UNIQUE, expires_at=at(clock.now(), days=-1)
    )
    await create_share_link(
        db_session, trainer, kind=ShareLinkKind.COACH_UNIQUE, use_count=1
    )  # exhausted (max_uses=1)

    async def query(session: AsyncSession) -> TrainerOccupancy:
        return await TenancyRepository(session).trainer_occupancy(trainer.id, now=clock.now())

    occupancy = await read(db_session, query)

    assert occupancy == TrainerOccupancy(
        active_player_links=1, active_coaches=1, active_share_links=1
    )
    assert occupancy.is_empty is False


async def test__trainer_occupancy__empty_trainer_is_empty_with_zero_counts(
    db_session: AsyncSession, hasher: PasswordHasher, clock: FrozenClock
) -> None:
    trainer = await create_trainer(db_session, hasher)

    async def query(session: AsyncSession) -> TrainerOccupancy:
        return await TenancyRepository(session).trainer_occupancy(trainer.id, now=clock.now())

    occupancy = await read(db_session, query)

    assert occupancy == TrainerOccupancy(0, 0, 0)
    assert occupancy.is_empty is True


def test__trainer_occupancy__error_details_are_counts_only() -> None:
    occupancy = TrainerOccupancy(active_player_links=1, active_coaches=2, active_share_links=3)

    assert occupancy.as_error_details() == {
        "active_player_links": "1",
        "active_coaches": "2",
        "active_share_links": "3",
    }
