from uuid import UUID

from pytest import mark
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.security import PasswordHasher
from src.models.enums import LinkStatus
from src.repositories.tenancy import TenancyRepository
from tests.fakes.clock import FrozenClock
from tests.helpers import (
    create_coach,
    create_player_profile,
    create_trainer,
    create_user,
    link_player,
    read,
)

pytestmark = mark.integration


async def test__tenant_user_ids__returns_only_users_whose_cached_context_depends_on_the_trainer(
    db_session: AsyncSession, hasher: PasswordHasher, clock: FrozenClock
) -> None:
    trainer = await create_trainer(db_session, hasher)
    active_parent = await create_user(db_session, hasher, email="active@example.com")
    ended_parent = await create_user(db_session, hasher, email="ended@example.com")
    child_login = await create_user(db_session, hasher, email="child@example.com")
    active_coach, _ = await create_coach(db_session, hasher, trainer)
    inactive_coach, inactive_coach_profile = await create_coach(
        db_session, hasher, trainer, email="coach2@example.com"
    )
    kid = await create_player_profile(
        db_session, active_parent, is_dependent=True, login_user=child_login
    )
    ended = await create_player_profile(db_session, ended_parent)
    await link_player(db_session, trainer, kid, linked_at=clock.now())
    ended_link = await link_player(db_session, trainer, ended, linked_at=clock.now())
    async with db_session.begin():
        ended_link.status = LinkStatus.INACTIVE
        db_session.add(ended_link)
        inactive_coach_profile.is_active = False
        db_session.add(inactive_coach_profile)

    async def ids(session: AsyncSession) -> set[UUID]:
        return set(await TenancyRepository(session).tenant_user_ids(trainer.id))

    assert await read(db_session, ids) == {active_parent.id, child_login.id, active_coach.id}
