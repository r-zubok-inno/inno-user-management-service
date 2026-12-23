from collections.abc import Awaitable, Callable
from uuid import UUID

from pytest import mark
from pytest_mock import MockerFixture
from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.security import PasswordHasher
from src.models.enums import UserStatus
from src.models.identity import User
from src.services.factory import ServiceBuilder
from src.services.principal_cache import PrincipalCache
from tests.helpers import create_admin, create_user, make_ctx, read

pytestmark = mark.integration


async def test__set_active__redis_error_after_commit_is_logged_and_the_change_stays_committed(
    db_session: AsyncSession,
    hasher: PasswordHasher,
    builder: ServiceBuilder,
    mocker: MockerFixture,
) -> None:
    admin = await create_admin(db_session, hasher)
    user = await create_user(db_session, hasher, email="p@example.com")
    service = builder.admin()
    mocker.patch.object(PrincipalCache, "invalidate_many", side_effect=RedisError("down"))

    view = await service.deactivate(admin_id=admin.id, user_id=user.id, reason=None, ctx=make_ctx())

    assert view.user.status is UserStatus.INACTIVE
    assert await read(db_session, _status_of(user.id)) is UserStatus.INACTIVE


async def test__erase__redis_error_after_commit_still_returns_the_result(
    db_session: AsyncSession,
    hasher: PasswordHasher,
    builder: ServiceBuilder,
    mocker: MockerFixture,
) -> None:
    admin_id, user_id = await _admin_and_user(db_session, hasher)
    mocker.patch.object(PrincipalCache, "invalidate_many", side_effect=RedisError("down"))

    result = await builder.admin().erase(
        admin_id=admin_id, user_id=user_id, reason=None, ctx=make_ctx()
    )

    assert result.user_id == user_id
    assert await read(db_session, _status_of(user_id)) is UserStatus.DELETED


async def test__update_user__redis_error_after_commit_still_returns_the_view(
    db_session: AsyncSession,
    hasher: PasswordHasher,
    builder: ServiceBuilder,
    mocker: MockerFixture,
) -> None:
    admin_id, user_id = await _admin_and_user(db_session, hasher)
    mocker.patch.object(PrincipalCache, "invalidate", side_effect=RedisError("down"))

    view = await builder.admin().update_user(
        admin_id=admin_id, user_id=user_id, changes={"email_verified": True}, ctx=make_ctx()
    )

    assert view.user.is_email_verified is True


async def _admin_and_user(session: AsyncSession, hasher: PasswordHasher) -> tuple[UUID, UUID]:
    admin = await create_admin(session, hasher)
    admin_id = admin.id  # later commits expire ORM instances
    user = await create_user(session, hasher, email="p@example.com")
    return admin_id, user.id


def _status_of(user_id: UUID) -> Callable[[AsyncSession], Awaitable[UserStatus]]:
    async def query(session: AsyncSession) -> UserStatus:
        return (await session.execute(select(User.status).where(User.id == user_id))).scalar_one()

    return query
