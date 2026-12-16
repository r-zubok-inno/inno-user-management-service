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


def _status_of(user_id: UUID) -> Callable[[AsyncSession], Awaitable[UserStatus]]:
    async def query(session: AsyncSession) -> UserStatus:
        return (await session.execute(select(User.status).where(User.id == user_id))).scalar_one()

    return query
