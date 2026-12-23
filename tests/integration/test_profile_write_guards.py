"""Profile writes are refused once the owner is no longer active (TASK-003 M4)."""

from datetime import date

from pytest import mark, raises
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.errors import DomainError, ErrorCode
from src.core.security import PasswordHasher
from src.models.enums import Gender, UserStatus
from src.models.profiles import PlayerProfile
from src.services.factory import ServiceBuilder
from src.services.players import NewDependent
from tests.helpers import create_player_profile, create_user, read

pytestmark = mark.integration


async def test__update_me__erased_user_is_unauthenticated(
    db_session: AsyncSession, hasher: PasswordHasher, builder: ServiceBuilder
) -> None:
    user = await create_user(db_session, hasher, status=UserStatus.DELETED)

    with raises(DomainError) as caught:
        await builder.profile().update_me(user.id, {"phone": "+000000000000"})

    assert caught.value.code is ErrorCode.UNAUTHENTICATED


async def test__create_dependent__erased_owner_is_not_found(
    db_session: AsyncSession, hasher: PasswordHasher, builder: ServiceBuilder
) -> None:
    owner = await create_user(db_session, hasher, status=UserStatus.DELETED)
    data = NewDependent(
        display_name="Test Child",
        birth_date=date(2016, 1, 1),
        gender=next(iter(Gender)),
        school=None,
        jersey_number=None,
        emergency_contact=None,
        trainer_ids=[],
        token_spend_requires_approval=False,
    )

    with raises(DomainError) as caught:
        await builder.players().create(owner.id, data, allow_duplicate=False)

    assert caught.value.code is ErrorCode.NOT_FOUND


async def test__update_dependent__erased_owner_is_not_found(
    db_session: AsyncSession, hasher: PasswordHasher, builder: ServiceBuilder
) -> None:
    owner = await create_user(db_session, hasher, status=UserStatus.DELETED)

    # A real dependent: with an unknown id the ownership lookup alone would answer NOT_FOUND.
    child = await create_player_profile(
        db_session, owner, is_dependent=True, birth_date=date(2016, 1, 1)
    )
    owner_id, child_id = owner.id, child.id  # the refused update rolls back and expires both

    with raises(DomainError) as caught:
        await builder.players().update(owner_id, child_id, {"school": "Test School"})

    school = await read(
        db_session,
        lambda session: session.scalar(
            select(PlayerProfile.school).where(PlayerProfile.id == child_id)
        ),
    )
    assert (caught.value.code, school) == (ErrorCode.NOT_FOUND, None)
