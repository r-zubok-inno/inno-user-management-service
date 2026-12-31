from collections.abc import Awaitable, Callable
from dataclasses import asdict
from json import dumps
from uuid import UUID

from fakeredis import FakeAsyncRedis
from pytest import mark, raises
from pytest_mock import MockerFixture
from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.errors import DomainError, ErrorCode
from src.core.security import PasswordHasher
from src.models.enums import UserStatus
from src.models.identity import User
from src.services.branding import PublicBrandingView
from src.services.factory import ServiceBuilder
from src.services.principal_cache import PrincipalCache
from tests.helpers import create_admin, create_trainer, create_user, make_ctx, read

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


async def test__deactivate__trainer_public_branding_is_no_longer_served_from_cache(
    db_session: AsyncSession, hasher: PasswordHasher, builder: ServiceBuilder
) -> None:
    admin = await create_admin(db_session, hasher)
    admin_id = admin.id  # later commits expire ORM instances
    trainer = await create_trainer(db_session, hasher)
    trainer_id = trainer.id
    await builder.branding().public_branding("acme")  # fills the 5 min cache

    await builder.admin().deactivate(
        admin_id=admin_id, user_id=trainer_id, reason=None, ctx=make_ctx()
    )

    with raises(DomainError) as refused:
        await builder.branding().public_branding("acme")
    assert refused.value.code is ErrorCode.NOT_FOUND


async def test__reactivate__trainer_public_branding_drops_an_entry_cached_while_inactive(
    db_session: AsyncSession,
    hasher: PasswordHasher,
    builder: ServiceBuilder,
    redis: FakeAsyncRedis,
) -> None:
    expected_business_name = "Acme Tennis"
    admin = await create_admin(db_session, hasher)
    admin_id = admin.id
    trainer = await create_trainer(db_session, hasher)
    trainer_id = trainer.id
    await builder.admin().deactivate(
        admin_id=admin_id, user_id=trainer_id, reason=None, ctx=make_ctx()
    )
    # A public read that started before the deactivation can store its answer after it.
    stale = PublicBrandingView("Stale Name", None, None, None)
    await redis.set("public_branding:acme", dumps(asdict(stale)))

    await builder.admin().reactivate(
        admin_id=admin_id, user_id=trainer_id, reason=None, ctx=make_ctx()
    )

    view = await builder.branding().public_branding("acme")
    assert view.business_name == expected_business_name


async def test__deactivate__trainer_branding_redis_error_still_commits_the_status(
    db_session: AsyncSession,
    hasher: PasswordHasher,
    builder: ServiceBuilder,
    redis: FakeAsyncRedis,
    mocker: MockerFixture,
) -> None:
    admin = await create_admin(db_session, hasher)
    admin_id = admin.id
    trainer = await create_trainer(db_session, hasher)
    trainer_id = trainer.id
    redis_error = RedisError("down")
    delete = mocker.patch.object(redis, "delete", side_effect=redis_error)

    view = await builder.admin().deactivate(
        admin_id=admin_id, user_id=trainer_id, reason=None, ctx=make_ctx()
    )

    delete.assert_called_once_with("public_branding:acme")
    assert view.user.status is UserStatus.INACTIVE
    stored = await read(db_session, lambda session: session.get_one(User, trainer_id))
    assert stored.status is UserStatus.INACTIVE


async def _admin_and_user(session: AsyncSession, hasher: PasswordHasher) -> tuple[UUID, UUID]:
    admin = await create_admin(session, hasher)
    admin_id = admin.id  # later commits expire ORM instances
    user = await create_user(session, hasher, email="p@example.com")
    return admin_id, user.id


def _status_of(user_id: UUID) -> Callable[[AsyncSession], Awaitable[UserStatus]]:
    async def query(session: AsyncSession) -> UserStatus:
        return (await session.execute(select(User.status).where(User.id == user_id))).scalar_one()

    return query
