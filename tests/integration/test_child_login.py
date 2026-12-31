from uuid import UUID

from pytest import mark, raises
from pytest_mock import MockerFixture
from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.context import RequestContext
from src.core.errors import DomainError, ErrorCode
from src.core.ports import JobName
from src.core.security import PasswordHasher
from src.models.audit import AuditLog
from src.models.enums import Role, UserStatus
from src.models.identity import Profile, RefreshToken, User
from src.models.profiles import PlayerProfile
from src.services.factory import ServiceBuilder
from src.services.principal_cache import PrincipalCache
from tests.conftest import STRONG_PASSWORD
from tests.fakes.queue import InMemoryJobQueue
from tests.helpers import create_player_profile, create_user, make_ctx, read

pytestmark = mark.integration


async def test__child_login__creates_user_with_synthetic_email_and_links_profile(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    hasher: PasswordHasher,
    job_queue: InMemoryJobQueue,
) -> None:
    parent, dependent = await _setup(db_session, hasher)

    result = await builder.child_logins().create(
        parent.id, dependent.id, username="kid.one", password=STRONG_PASSWORD, email=None
    )

    user = await read(db_session, lambda s: s.get(User, result.user_id))
    assert user is not None
    assert (user.role, user.username, user.status) == (Role.PLAYER, "kid.one", UserStatus.ACTIVE)
    assert user.email.startswith("child+") and user.email.endswith("@users.invalid")
    assert result.player_profile_id == dependent.id
    assert job_queue.sent == []  # a synthetic address gets no verification mail


async def test__child_login__real_email_queues_a_verification_mail(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    hasher: PasswordHasher,
    job_queue: InMemoryJobQueue,
) -> None:
    parent, dependent = await _setup(db_session, hasher)

    await builder.child_logins().create(
        parent.id,
        dependent.id,
        username="kid.two",
        password=STRONG_PASSWORD,
        email="kid@example.com",
    )

    assert [job.job for job in job_queue.sent] == [JobName.SEND_VERIFICATION_EMAIL]


async def test__child_login__resend_verification_skips_a_synthetic_address(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    hasher: PasswordHasher,
    job_queue: InMemoryJobQueue,
) -> None:
    parent, dependent = await _setup(db_session, hasher)
    result = await builder.child_logins().create(
        parent.id, dependent.id, username="kid.one", password=STRONG_PASSWORD, email=None
    )

    await builder.auth().resend_verification(result.user_id)

    assert job_queue.sent == []


async def test__child_login__second_login_and_taken_username_are_conflicts(
    db_session: AsyncSession, builder: ServiceBuilder, hasher: PasswordHasher
) -> None:
    parent, dependent = await _setup(db_session, hasher)
    sibling = await create_player_profile(db_session, parent, display_name="Sib", is_dependent=True)
    sibling_id = sibling.id
    parent_id, dependent_id = parent.id, dependent.id
    service = builder.child_logins()
    await service.create(
        parent_id, dependent_id, username="kid.one", password=STRONG_PASSWORD, email=None
    )

    with raises(DomainError) as second:
        await service.create(
            parent_id, dependent_id, username="kid.x", password=STRONG_PASSWORD, email=None
        )
    with raises(DomainError) as taken:
        await service.create(
            parent_id, sibling_id, username="kid.one", password=STRONG_PASSWORD, email=None
        )

    assert second.value.code is ErrorCode.INVALID_STATE_TRANSITION
    assert taken.value.code is ErrorCode.USERNAME_TAKEN


async def test__child_login__weak_password_and_foreign_profile_are_rejected(
    db_session: AsyncSession, builder: ServiceBuilder, hasher: PasswordHasher
) -> None:
    parent, dependent = await _setup(db_session, hasher)
    stranger = await create_user(db_session, hasher, email="stranger@example.com")
    parent_id, stranger_id, dependent_id = parent.id, stranger.id, dependent.id

    with raises(DomainError) as weak:
        await builder.child_logins().create(
            parent_id, dependent_id, username="kid.one", password="password1234", email=None
        )
    with raises(DomainError) as foreign:
        await builder.child_logins().create(
            stranger_id, dependent_id, username="kid.one", password=STRONG_PASSWORD, email=None
        )

    assert weak.value.code is ErrorCode.WEAK_PASSWORD
    assert foreign.value.code is ErrorCode.NOT_FOUND


async def test__child_login__inactive_parent_gets_no_new_login(
    db_session: AsyncSession, builder: ServiceBuilder, hasher: PasswordHasher
) -> None:
    parent = await create_user(
        db_session, hasher, email="parent@example.com", status=UserStatus.INACTIVE
    )
    dependent = await create_player_profile(db_session, parent, is_dependent=True)

    with raises(DomainError) as raised:
        await builder.child_logins().create(
            parent.id, dependent.id, username="kid.one", password=STRONG_PASSWORD, email=None
        )

    assert raised.value.code is ErrorCode.NOT_FOUND


async def test__child_login__removing_the_dependent_disables_the_login_and_its_sessions(
    db_session: AsyncSession, builder: ServiceBuilder, hasher: PasswordHasher
) -> None:
    parent, dependent = await _setup(db_session, hasher)
    parent_id, dependent_id = parent.id, dependent.id
    created = await builder.child_logins().create(
        parent_id, dependent_id, username="kid.one", password=STRONG_PASSWORD, email=None
    )
    ctx: RequestContext = make_ctx()
    await builder.auth().login("kid.one", STRONG_PASSWORD, ctx)

    await builder.players().delete(parent_id, dependent_id)

    assert await _status_and_open_tokens(db_session, created.user_id) == (UserStatus.INACTIVE, 0)


async def test__child_login__child_inherits_the_parents_timezone(
    db_session: AsyncSession, builder: ServiceBuilder, hasher: PasswordHasher
) -> None:
    parent, dependent = await _setup(db_session, hasher)
    parent_id, dependent_id = parent.id, dependent.id
    async with db_session.begin():
        parent_profile = await db_session.get_one(Profile, parent_id)
        parent_profile.timezone = "Europe/Vilnius"  # not the "UTC" every test user starts with

    created = await builder.child_logins().create(
        parent_id, dependent_id, username="kid.one", password=STRONG_PASSWORD, email=None
    )

    child_profile = await read(db_session, lambda s: s.get_one(Profile, created.user_id))
    assert child_profile.timezone == "Europe/Vilnius"


async def test__child_login__removal_succeeds_when_cache_invalidation_fails_after_commit(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    hasher: PasswordHasher,
    mocker: MockerFixture,
) -> None:
    parent, dependent = await _setup(db_session, hasher)
    parent_id, dependent_id = parent.id, dependent.id
    created = await builder.child_logins().create(
        parent_id, dependent_id, username="kid.one", password=STRONG_PASSWORD, email=None
    )
    await builder.auth().login("kid.one", STRONG_PASSWORD, make_ctx())
    invalidate = mocker.patch.object(PrincipalCache, "invalidate", side_effect=RedisError("down"))

    await builder.players().delete(parent_id, dependent_id)  # must not raise

    invalidate.assert_awaited_once_with(created.user_id)
    assert await _status_and_open_tokens(db_session, created.user_id) == (UserStatus.INACTIVE, 0)


@mark.parametrize(
    ("username", "display_name", "email", "password"),
    [
        ("vkqzjwpxrmth", "Kid", None, "vkqzjwpxrmth"),
        ("kid.one", "Xq7wVkzp9rTm", None, "Xq7wVkzp9rTm"),
        ("kid.one", "Kid", "zpwqkvxj@example.com", "zpwqkvxj@example.com"),
    ],
    ids=["username", "display_name", "email"],
)
async def test__child_login__password_based_on_the_childs_own_details_is_weak(
    username: str,
    display_name: str,
    email: str | None,
    password: str,
    db_session: AsyncSession,
    builder: ServiceBuilder,
    hasher: PasswordHasher,
) -> None:
    parent = await create_user(db_session, hasher, email="parent@example.com")
    dependent = await create_player_profile(
        db_session, parent, display_name=display_name, is_dependent=True
    )
    await hasher.validate_policy(password)  # control: strong enough without the child's details

    with raises(DomainError) as raised:
        await builder.child_logins().create(
            parent.id, dependent.id, username=username, password=password, email=email
        )

    assert raised.value.code is ErrorCode.WEAK_PASSWORD


async def test__child_login__create_and_removal_are_audited_against_the_parent(
    db_session: AsyncSession, builder: ServiceBuilder, hasher: PasswordHasher
) -> None:
    parent, dependent = await _setup(db_session, hasher)
    parent_id, dependent_id = parent.id, dependent.id

    created = await builder.child_logins().create(
        parent_id, dependent_id, username="kid.one", password=STRONG_PASSWORD, email=None
    )
    await builder.players().delete(parent_id, dependent_id)

    assert await _child_login_audit_rows(db_session) == [
        ("player.child_login_created", parent_id, "player_profile", dependent_id),
        ("player.child_login_disabled", parent_id, "user", created.user_id),
    ]


async def test__child_login__removing_a_dependent_without_login_writes_no_login_audit_row(
    db_session: AsyncSession, builder: ServiceBuilder, hasher: PasswordHasher
) -> None:
    parent, dependent = await _setup(db_session, hasher)

    await builder.players().delete(parent.id, dependent.id)

    assert await _child_login_audit_rows(db_session) == []


async def _setup(db_session: AsyncSession, hasher: PasswordHasher) -> tuple[User, PlayerProfile]:
    parent = await create_user(db_session, hasher, email="parent@example.com")
    dependent = await create_player_profile(
        db_session, parent, display_name="Kid", is_dependent=True
    )
    return parent, dependent


async def _status_and_open_tokens(
    db_session: AsyncSession, user_id: UUID
) -> tuple[UserStatus, int]:
    async def query(session: AsyncSession) -> tuple[UserStatus, int]:
        status = await session.execute(select(User.status).where(User.id == user_id))
        open_tokens = await session.execute(
            select(RefreshToken.id).where(
                RefreshToken.user_id == user_id, RefreshToken.revoked_at.is_(None)
            )
        )
        return status.scalar_one(), len(open_tokens.all())

    return await read(db_session, query)


async def _child_login_audit_rows(
    db_session: AsyncSession,
) -> list[tuple[str, UUID | None, str, UUID | None]]:
    async def query(session: AsyncSession) -> list[tuple[str, UUID | None, str, UUID | None]]:
        rows = await session.execute(
            select(AuditLog)
            .where(AuditLog.action.startswith("player.child_login"))
            .order_by(AuditLog.id)
        )
        return [
            (row.action, row.actor_user_id, row.target_type, row.target_id)
            for row in rows.scalars()
        ]

    return await read(db_session, query)
