from pytest import mark
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.security import PasswordHasher
from src.models.enums import LinkStatus, Role, ShareLinkKind
from tests.fakes.clock import FrozenClock
from tests.helpers import (
    create_coach,
    create_player_profile,
    create_share_link,
    create_trainer,
    create_user,
    link_player,
)

pytestmark = mark.integration


async def test__factories__build_a_linked_graph(
    db_session: AsyncSession, hasher: PasswordHasher, clock: FrozenClock
) -> None:
    trainer = await create_trainer(db_session, hasher, slug="acme")
    parent = await create_user(db_session, hasher, email="parent@example.com", role=Role.PLAYER)
    profile = await create_player_profile(db_session, parent)
    link = await link_player(db_session, trainer, profile, linked_at=clock.now())
    coach, coach_profile = await create_coach(db_session, hasher, trainer)
    share = await create_share_link(db_session, trainer)

    assert (link.status, coach.role, coach_profile.trainer_id) == (
        LinkStatus.ACTIVE,
        Role.COACH,
        trainer.id,
    )
    assert share.trainer_id == trainer.id


async def test__factories__coach_unique_share_link_defaults_satisfy_kind_shape(
    db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    trainer = await create_trainer(db_session, hasher)

    share = await create_share_link(db_session, trainer, kind=ShareLinkKind.COACH_UNIQUE)

    assert (share.max_uses, share.target_email is not None, share.expires_at is not None) == (
        1,
        True,
        True,
    )
