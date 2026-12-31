from datetime import timedelta
from uuid import UUID, uuid4, uuid7

from fakeredis import FakeAsyncRedis
from pytest import fixture, mark, param, raises
from pytest_mock import MockerFixture
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.errors import DomainError, ErrorCode
from src.core.ports import JobName
from src.core.security import PasswordHasher
from src.models.audit import AuditLog
from src.models.enums import LinkStatus, Role, ShareLinkEventKind, ShareLinkKind, UserStatus
from src.models.identity import User
from src.models.profiles import (
    CoachProfile,
    PlayerProfile,
    ShareLink,
    ShareLinkEvent,
    TrainerPlayerLink,
)
from src.repositories.share_links import ShareLinkRepository
from src.repositories.users import UserRepository
from src.services.factory import ServiceBuilder
from src.services.principal_cache import PrincipalCache, PrincipalState
from src.services.registration import NewAccount, Redemption, RegistrationService
from tests.conftest import STRONG_PASSWORD
from tests.fakes.camps import FakeCampSubmissionReader
from tests.fakes.clock import FrozenClock
from tests.fakes.queue import InMemoryJobQueue
from tests.helpers import (
    create_admin,
    create_coach,
    create_player_profile,
    create_share_link,
    create_trainer,
    create_user,
    link_player,
    make_ctx,
    read,
)

pytestmark = mark.integration

_EMAIL = "new@example.com"


@fixture
async def trainer(db_session: AsyncSession, hasher: PasswordHasher) -> User:
    return await create_trainer(db_session, hasher)


@fixture
async def static_link(db_session: AsyncSession, trainer: User) -> ShareLink:
    return await create_share_link(db_session, trainer)


@fixture
async def coach_link(db_session: AsyncSession, trainer: User, clock: FrozenClock) -> ShareLink:
    return await create_share_link(
        db_session,
        trainer,
        kind=ShareLinkKind.COACH_UNIQUE,
        target_email=_EMAIL,
        expires_at=clock.now() + timedelta(days=7),
    )


async def test__registration__player_signup_builds_the_graph_and_queues_both_mails(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    trainer: User,
    static_link: ShareLink,
    job_queue: InMemoryJobQueue,
) -> None:
    result = await builder.registration().register(static_link.code, _account(), make_ctx())

    profile = (await _rows(db_session, PlayerProfile))[0]
    link = (await _rows(db_session, TrainerPlayerLink))[0]
    event = (await _rows(db_session, ShareLinkEvent))[0]
    audit = (await _rows(db_session, AuditLog))[0]
    assert (result.user.role, result.tokens.trainer_id) == (Role.PLAYER, trainer.id)
    assert (profile.owner_user_id, profile.is_dependent, profile.display_name) == (
        result.user.id,
        False,
        "Nina Player",
    )
    assert (link.trainer_id, link.player_profile_id, link.share_link_id) == (
        trainer.id,
        profile.id,
        static_link.id,
    )
    assert event.kind is ShareLinkEventKind.REGISTERED
    assert (audit.action, audit.target_id) == ("share_link.redeemed", static_link.id)
    assert await _use_count(db_session, static_link.id) == 1
    assert {item.job for item in job_queue.sent} == {
        JobName.SEND_WELCOME_EMAIL,
        JobName.SEND_VERIFICATION_EMAIL,
    }


async def test__registration__coach_signup_creates_the_coach_and_uses_up_the_link(
    db_session: AsyncSession, builder: ServiceBuilder, trainer: User, coach_link: ShareLink
) -> None:
    service = builder.registration()
    # A rolled-back call expires loaded rows, so plain values are read up front.
    code, trainer_id = coach_link.code, trainer.id

    result = await service.register(code, _account("New@Example.com"), make_ctx())
    user_id, role = result.user.id, result.user.role
    with raises(DomainError) as raised:
        await service.register(code, _account(), make_ctx())

    coach = (await _rows(db_session, CoachProfile))[0]
    assert (role, coach.user_id, coach.trainer_id) == (
        Role.COACH,
        user_id,
        trainer_id,
    )
    assert await _rows(db_session, PlayerProfile) == []
    assert raised.value.code is ErrorCode.SHARE_LINK_INVALID


async def test__registration__coach_link_rejects_another_email(
    db_session: AsyncSession, builder: ServiceBuilder, coach_link: ShareLink
) -> None:
    link_id = coach_link.id

    with raises(DomainError) as raised:
        await builder.registration().register(
            coach_link.code, _account("other@example.com"), make_ctx()
        )

    assert raised.value.code is ErrorCode.LINK_EMAIL_MISMATCH
    assert await _use_count(db_session, link_id) == 0


async def test__registration__coach_link_checks_the_target_before_the_account_lookup(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    coach_link: ShareLink,
    hasher: PasswordHasher,
) -> None:
    # ACCOUNT_EXISTS here would tell the code holder which emails are registered.
    await create_user(db_session, hasher, email="other@example.com")

    with raises(DomainError) as raised:
        await builder.registration().register(
            coach_link.code, _account("other@example.com"), make_ctx()
        )

    assert raised.value.code is ErrorCode.LINK_EMAIL_MISMATCH


@mark.parametrize("case", ["unknown", "malformed", "inactive", "expired", "exhausted", "trainer"])
async def test__registration__unusable_code_is_one_error_and_creates_nothing(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    trainer: User,
    clock: FrozenClock,
    case: str,
) -> None:
    link = await create_share_link(
        db_session,
        trainer,
        kind=ShareLinkKind.COACH_UNIQUE,
        target_email=_EMAIL,
        expires_at=clock.now() + timedelta(days=1),
        use_count=1 if case == "exhausted" else 0,
        is_active=case != "inactive",
    )
    code = {"unknown": "a" * 22, "malformed": "bad\x00code"}.get(case, link.code)
    if case == "expired":
        clock.advance(timedelta(days=1))
    if case == "trainer":
        async with db_session.begin():
            locked = await UserRepository(db_session).get_for_update(trainer.id)
            assert locked is not None
            locked.status = UserStatus.INACTIVE

    with raises(DomainError) as raised:
        await builder.registration().register(code, _account(), make_ctx())

    assert raised.value.code is ErrorCode.SHARE_LINK_INVALID
    assert [user.id for user in await _rows(db_session, User)] == [trainer.id]


async def test__registration__existing_email_is_account_exists_with_a_hint(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    static_link: ShareLink,
    hasher: PasswordHasher,
) -> None:
    await create_user(db_session, hasher, email=_EMAIL)

    link_id = static_link.id

    with raises(DomainError) as raised:
        await builder.registration().register(static_link.code, _account(), make_ctx())

    assert raised.value.code is ErrorCode.ACCOUNT_EXISTS
    assert raised.value.details == {"action": "login_then_redeem"}
    assert await _use_count(db_session, link_id) == 0


async def test__registration__lost_email_race_is_account_exists(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    static_link: ShareLink,
    hasher: PasswordHasher,
    mocker: MockerFixture,
) -> None:
    await create_user(db_session, hasher, email=_EMAIL)
    # Simulates the other registration committing between the check and the insert.
    mocker.patch.object(UserRepository, "find_by_email", return_value=None)

    with raises(DomainError) as raised:
        await builder.registration().register(static_link.code, _account(), make_ctx())

    assert raised.value.code is ErrorCode.ACCOUNT_EXISTS


async def test__registration__weak_password_writes_nothing(
    db_session: AsyncSession, builder: ServiceBuilder, static_link: ShareLink
) -> None:
    link_id = static_link.id

    with raises(DomainError) as raised:
        await builder.registration().register(
            static_link.code, _account(password="password1234"), make_ctx()
        )

    assert raised.value.code is ErrorCode.WEAK_PASSWORD
    assert await _use_count(db_session, link_id) == 0


async def test__registration__new_account_cannot_claim_dependents(
    builder: ServiceBuilder, static_link: ShareLink
) -> None:
    with raises(DomainError) as raised:
        await builder.registration().register(
            static_link.code, _account(player_profile_ids=(uuid4(),)), make_ctx()
        )

    assert raised.value.code is ErrorCode.NOT_FOUND


async def test__redeem__links_own_and_dependent_profiles_once(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    trainer: User,
    static_link: ShareLink,
    hasher: PasswordHasher,
) -> None:
    parent = await create_user(db_session, hasher, email_verified=True)
    own = await create_player_profile(db_session, parent)
    child = await create_player_profile(db_session, parent, display_name="Kid", is_dependent=True)
    service = builder.registration()

    first = await _redeem(service, static_link, parent, (own.id, child.id))
    second = await _redeem(service, static_link, parent, (own.id, child.id))

    assert (first.trainer_id, first.linked_player_profile_ids, first.already_linked) == (
        trainer.id,
        [own.id, child.id],
        False,
    )
    assert (second.linked_player_profile_ids, second.already_linked) == ([], True)
    assert await _use_count(db_session, static_link.id) == 1


async def test__redeem__links_only_the_listed_profiles(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    static_link: ShareLink,
    hasher: PasswordHasher,
) -> None:
    parent = await create_user(db_session, hasher, email_verified=True)
    await create_player_profile(db_session, parent)
    child = await create_player_profile(db_session, parent, display_name="Kid", is_dependent=True)

    result = await _redeem(builder.registration(), static_link, parent, (child.id,))

    links = await _rows(db_session, TrainerPlayerLink)
    assert result.linked_player_profile_ids == [child.id]
    assert [link.player_profile_id for link in links] == [child.id]


async def test__redeem__parent_with_dependents_must_list_profiles(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    static_link: ShareLink,
    hasher: PasswordHasher,
) -> None:
    parent = await create_user(db_session, hasher, email_verified=True)
    await create_player_profile(db_session, parent, display_name="Kid", is_dependent=True)

    with raises(DomainError) as refused:
        await _redeem(builder.registration(), static_link, parent)

    assert refused.value.code is ErrorCode.VALIDATION_ERROR
    assert await _rows(db_session, TrainerPlayerLink) == []


async def test__redeem__reactivates_an_ended_link(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    trainer: User,
    static_link: ShareLink,
    hasher: PasswordHasher,
    clock: FrozenClock,
) -> None:
    player = await create_user(db_session, hasher, email_verified=True)
    own = await create_player_profile(db_session, player)
    await link_player(db_session, trainer, own, status=LinkStatus.INACTIVE, linked_at=clock.now())

    result = await _redeem(builder.registration(), static_link, player)

    links = await _rows(db_session, TrainerPlayerLink)
    assert result.linked_player_profile_ids == [own.id]
    assert [(link.status, link.share_link_id) for link in links] == [
        (LinkStatus.ACTIVE, static_link.id)
    ]


async def test__redeem__foreign_dependent_is_not_found_and_nothing_is_linked(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    static_link: ShareLink,
    hasher: PasswordHasher,
) -> None:
    parent = await create_user(db_session, hasher, email_verified=True)
    stranger = await create_user(db_session, hasher, email="s@example.com")
    foreign = await create_player_profile(db_session, stranger, is_dependent=True)

    with raises(DomainError) as raised:
        await _redeem(builder.registration(), static_link, parent, (foreign.id,))

    assert raised.value.code is ErrorCode.NOT_FOUND
    assert await _rows(db_session, TrainerPlayerLink) == []


async def test__redeem__child_login_is_refused_before_the_verification_check(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    static_link: ShareLink,
    hasher: PasswordHasher,
) -> None:
    parent = await create_user(db_session, hasher, email="p@example.com")
    child = await create_user(db_session, hasher, email="child+1@users.invalid")
    await create_player_profile(db_session, parent, is_dependent=True, login_user=child)

    with raises(DomainError) as raised:
        await _redeem(builder.registration(), static_link, child)

    assert raised.value.code is ErrorCode.CHILD_CANNOT_REDEEM


async def test__redeem__every_blocked_child_attempt_queues_a_parent_notice(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    static_link: ShareLink,
    hasher: PasswordHasher,
    job_queue: InMemoryJobQueue,
) -> None:
    child = await _create_child(db_session, hasher)
    profile = (await _rows(db_session, PlayerProfile))[0]
    service = builder.registration()
    code, child_id = static_link.code, child.id
    link_id, profile_id = static_link.id, profile.id

    for _ in range(3):
        with raises(DomainError):
            await service.redeem(code, user_id=child_id, player_profile_ids=(), ctx=make_ctx())

    notice = (
        JobName.NOTIFY_PARENT_SHARE_LINK_BLOCKED,
        f"notify_parent_share_link_blocked:{profile_id}:{link_id}",
        {"player_profile_id": str(profile_id), "share_link_id": str(link_id)},
    )
    assert [(item.job, item.job_id, item.kwargs) for item in job_queue.sent] == [notice] * 3


async def test__redeem__child_with_unknown_code_is_refused_without_a_parent_notice(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    static_link: ShareLink,
    hasher: PasswordHasher,
    job_queue: InMemoryJobQueue,
) -> None:
    child = await _create_child(db_session, hasher)
    unknown_code = static_link.code[::-1]

    with raises(DomainError) as raised:
        await builder.registration().redeem(
            unknown_code, user_id=child.id, player_profile_ids=(), ctx=make_ctx()
        )

    assert raised.value.code is ErrorCode.CHILD_CANNOT_REDEEM
    assert job_queue.sent == []


async def test__redeem__child_without_an_active_profile_queues_no_parent_notice(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    static_link: ShareLink,
    hasher: PasswordHasher,
    job_queue: InMemoryJobQueue,
) -> None:
    child = await _create_child(db_session, hasher)
    profile = (await _rows(db_session, PlayerProfile))[0]
    async with db_session.begin():
        profile.is_active = False

    with raises(DomainError) as raised:
        await _redeem(builder.registration(), static_link, child)

    assert raised.value.code is ErrorCode.CHILD_CANNOT_REDEEM
    assert job_queue.sent == []


async def test__redeem__child_with_coach_link_is_refused_and_the_parent_is_notified(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    coach_link: ShareLink,
    hasher: PasswordHasher,
    job_queue: InMemoryJobQueue,
) -> None:
    child = await _create_child(db_session, hasher)

    with raises(DomainError) as raised:
        await _redeem(builder.registration(), coach_link, child)

    assert raised.value.code is ErrorCode.CHILD_CANNOT_REDEEM
    assert [item.job for item in job_queue.sent] == [JobName.NOTIFY_PARENT_SHARE_LINK_BLOCKED]


@mark.parametrize("state", ["deactivated", "expired"])
async def test__redeem__child_with_unusable_link_still_notifies_the_parent(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    trainer: User,
    hasher: PasswordHasher,
    job_queue: InMemoryJobQueue,
    clock: FrozenClock,
    state: str,
) -> None:
    # A coach invite: a static player link cannot carry an expiry.
    link = await create_share_link(
        db_session,
        trainer,
        kind=ShareLinkKind.COACH_UNIQUE,
        target_email=_EMAIL,
        is_active=state != "deactivated",
        expires_at=clock.now() + timedelta(days=-1 if state == "expired" else 1),
    )
    child = await _create_child(db_session, hasher)

    with raises(DomainError) as raised:
        await _redeem(builder.registration(), link, child)

    assert raised.value.code is ErrorCode.CHILD_CANNOT_REDEEM
    assert [item.job for item in job_queue.sent] == [JobName.NOTIFY_PARENT_SHARE_LINK_BLOCKED]


async def test__redeem__impersonated_child_attempt_does_not_notify_the_parent(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    static_link: ShareLink,
    hasher: PasswordHasher,
    job_queue: InMemoryJobQueue,
) -> None:
    admin = await create_admin(db_session, hasher)
    child = await _create_child(db_session, hasher)

    with raises(DomainError) as raised:
        await builder.registration().redeem(
            static_link.code,
            user_id=child.id,
            player_profile_ids=(),
            ctx=make_ctx(),
            act_user_id=admin.id,
        )

    assert raised.value.code is ErrorCode.CHILD_CANNOT_REDEEM
    assert job_queue.sent == []


@mark.parametrize(
    "database_error",
    [
        OperationalError("SELECT", {}, Exception("down")),
        # asyncpg connect failures reach the caller unwrapped by SQLAlchemy.
        ConnectionRefusedError("down"),
    ],
    ids=["sqlalchemy_error", "os_error"],
)
async def test__redeem__child_refusal_survives_a_database_error_and_keeps_the_notice(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    static_link: ShareLink,
    hasher: PasswordHasher,
    job_queue: InMemoryJobQueue,
    mocker: MockerFixture,
    database_error: Exception,
) -> None:
    child = await _create_child(db_session, hasher)
    service = builder.registration()
    code, child_id = static_link.code, child.id
    lookup = mocker.patch.object(ShareLinkRepository, "find_id_by_code", side_effect=database_error)

    async def attempt() -> ErrorCode:
        with raises(DomainError) as refused:
            await service.redeem(code, user_id=child_id, player_profile_ids=(), ctx=make_ctx())
        return refused.value.code

    codes = [await attempt()]
    queued_during_outage = list(job_queue.sent)
    mocker.stop(lookup)
    codes.append(await attempt())

    assert codes == [ErrorCode.CHILD_CANNOT_REDEEM] * 2
    assert queued_during_outage == []
    assert [item.job for item in job_queue.sent] == [JobName.NOTIFY_PARENT_SHARE_LINK_BLOCKED]


async def test__redeem__unverified_email_is_refused(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    static_link: ShareLink,
    hasher: PasswordHasher,
) -> None:
    player = await create_user(db_session, hasher)

    with raises(DomainError) as raised:
        await _redeem(builder.registration(), static_link, player)

    assert raised.value.code is ErrorCode.EMAIL_NOT_VERIFIED


@mark.parametrize(
    ("role", "kind"),
    [
        (Role.PLAYER, ShareLinkKind.COACH_UNIQUE),
        (Role.COACH, ShareLinkKind.PLAYER_STATIC),
        (Role.TRAINER, ShareLinkKind.PLAYER_STATIC),
    ],
)
async def test__redeem__role_and_kind_mismatch_is_wrong_link_kind(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    trainer: User,
    hasher: PasswordHasher,
    clock: FrozenClock,
    role: Role,
    kind: ShareLinkKind,
) -> None:
    user = await create_user(db_session, hasher, email=_EMAIL, role=role, email_verified=True)
    link = await create_share_link(
        db_session,
        trainer,
        kind=kind,
        target_email=_EMAIL if kind is ShareLinkKind.COACH_UNIQUE else None,
        expires_at=clock.now() + timedelta(days=1) if kind is ShareLinkKind.COACH_UNIQUE else None,
    )

    with raises(DomainError) as raised:
        await _redeem(builder.registration(), link, user)

    assert raised.value.code is ErrorCode.WRONG_LINK_KIND


async def test__redeem__coach_under_another_trainer_is_already_assigned(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    coach_link: ShareLink,
    hasher: PasswordHasher,
) -> None:
    other = await create_trainer(db_session, hasher, email="o@example.com", slug="o")
    coach, _ = await create_coach(db_session, hasher, other, email=_EMAIL)

    link_id, other_id = coach_link.id, other.id

    with raises(DomainError) as raised:
        await _redeem(builder.registration(), coach_link, coach)

    assert raised.value.code is ErrorCode.COACH_ALREADY_ASSIGNED
    assert raised.value.details == {
        "trainer_id": str(other_id),
        "trainer_business_name": "Acme Tennis",
    }
    assert await _use_count(db_session, link_id) == 0


async def test__redeem__deactivated_coach_joins_the_new_trainer(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    trainer: User,
    coach_link: ShareLink,
    hasher: PasswordHasher,
) -> None:
    other = await create_trainer(db_session, hasher, email="o@example.com", slug="o")
    coach, _ = await create_coach(db_session, hasher, other, email=_EMAIL, is_active=False)

    result = await _redeem(builder.registration(), coach_link, coach)

    rows = await _rows(db_session, CoachProfile)
    assert (result.trainer_id, result.already_linked) == (trainer.id, False)
    assert [row.trainer_id for row in rows if row.is_active] == [trainer.id]


async def test__share_link_repository__claim_use_refuses_an_exhausted_link(
    db_session: AsyncSession, trainer: User, clock: FrozenClock
) -> None:
    link = await create_share_link(
        db_session,
        trainer,
        kind=ShareLinkKind.COACH_UNIQUE,
        expires_at=clock.now() + timedelta(days=1),
        use_count=1,
    )

    async with db_session.begin():
        claimed = await ShareLinkRepository(db_session).claim_use(link.id, now=clock.now())

    assert claimed is False


async def test__redeem__coach_link_for_another_email_is_refused(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    coach_link: ShareLink,
    hasher: PasswordHasher,
) -> None:
    coach = await create_user(
        db_session, hasher, email="other@example.com", role=Role.COACH, email_verified=True
    )
    link_id = coach_link.id

    with raises(DomainError) as raised:
        await _redeem(builder.registration(), coach_link, coach)

    assert raised.value.code is ErrorCode.LINK_EMAIL_MISMATCH
    assert await _rows(db_session, CoachProfile) == []
    assert await _use_count(db_session, link_id) == 0


@mark.parametrize("path", ["register", "redeem"])
async def test__coach_link__does_not_match_an_address_that_only_casefolds_equal(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    trainer: User,
    hasher: PasswordHasher,
    clock: FrozenClock,
    path: str,
) -> None:
    lookalike = "straße@example.com"
    link = await create_share_link(
        db_session,
        trainer,
        kind=ShareLinkKind.COACH_UNIQUE,
        target_email="strasse@example.com",
        expires_at=clock.now() + timedelta(days=7),
    )
    service = builder.registration()

    with raises(DomainError) as raised:
        if path == "register":
            await service.register(link.code, _account(lookalike), make_ctx())
        else:
            coach = await create_user(
                db_session, hasher, email=lookalike, role=Role.COACH, email_verified=True
            )
            await _redeem(service, link, coach)

    assert raised.value.code is ErrorCode.LINK_EMAIL_MISMATCH
    assert await _rows(db_session, CoachProfile) == []


@mark.parametrize("status", [UserStatus.PENDING, UserStatus.INACTIVE, UserStatus.DELETED])
async def test__redeem__caller_that_is_not_active_is_unauthenticated(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    static_link: ShareLink,
    hasher: PasswordHasher,
    status: UserStatus,
) -> None:
    player = await create_user(db_session, hasher, status=status, email_verified=True)
    link_id = static_link.id

    with raises(DomainError) as raised:
        await _redeem(builder.registration(), static_link, player)

    assert raised.value.code is ErrorCode.UNAUTHENTICATED
    assert await _rows(db_session, TrainerPlayerLink) == []
    assert await _use_count(db_session, link_id) == 0


@mark.parametrize("impersonated", [False, True])
async def test__redeem__audit_row_names_the_impersonating_admin(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    static_link: ShareLink,
    hasher: PasswordHasher,
    impersonated: bool,
) -> None:
    admin = await create_admin(db_session, hasher)
    player = await create_user(db_session, hasher, email_verified=True)
    act_user_id = admin.id if impersonated else None

    await builder.registration().redeem(
        static_link.code,
        user_id=player.id,
        player_profile_ids=(),
        ctx=make_ctx(),
        act_user_id=act_user_id,
    )

    audit = (await _rows(db_session, AuditLog))[0]
    assert (audit.action, audit.actor_user_id, audit.act_user_id) == (
        "share_link.redeemed",
        player.id,
        act_user_id,
    )


async def test__redeem__drops_the_cached_principal_of_caller_and_child_login(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    static_link: ShareLink,
    hasher: PasswordHasher,
    redis: FakeAsyncRedis,
) -> None:
    parent = await create_user(db_session, hasher, email_verified=True)
    child = await create_user(db_session, hasher, email="child+1@users.invalid")
    dependent = await create_player_profile(db_session, parent, is_dependent=True, login_user=child)
    bystander = await create_user(db_session, hasher, email="s@example.com")
    cache = PrincipalCache(redis, ttl_seconds=60)
    for user_id in (parent.id, child.id, bystander.id):
        await _cache_principal(cache, user_id)

    await _redeem(builder.registration(), static_link, parent, (dependent.id,))

    assert await cache.get(parent.id, None) is None
    assert await cache.get(child.id, None) is None
    assert await cache.get(bystander.id, None) is not None


async def test__redeem__coach_join_drops_the_cached_principal(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    coach_link: ShareLink,
    hasher: PasswordHasher,
    redis: FakeAsyncRedis,
) -> None:
    coach = await create_user(
        db_session, hasher, email=_EMAIL, role=Role.COACH, email_verified=True
    )
    cache = PrincipalCache(redis, ttl_seconds=60)
    await _cache_principal(cache, coach.id)

    await _redeem(builder.registration(), coach_link, coach)

    assert await cache.get(coach.id, None) is None


def _account(
    email: str = _EMAIL,
    *,
    password: str = STRONG_PASSWORD,
    player_profile_ids: tuple[UUID, ...] = (),
) -> NewAccount:
    return NewAccount(
        email=email,
        password=password,
        first_name="Nina",
        last_name="Player",
        phone=None,
        timezone="Europe/Minsk",
        player_profile_ids=player_profile_ids,
    )


async def _create_child(session: AsyncSession, hasher: PasswordHasher) -> User:
    parent = await create_user(session, hasher, email="p@example.com")
    child = await create_user(session, hasher, email="child+1@users.invalid")
    await create_player_profile(session, parent, is_dependent=True, login_user=child)
    return child


async def _cache_principal(cache: PrincipalCache, user_id: UUID) -> None:
    state = PrincipalState(Role.PLAYER, UserStatus.ACTIVE, False, True, False)
    assert await cache.set(user_id, None, state, generation=await cache.generation(user_id))


async def _redeem(
    service: RegistrationService,
    link: ShareLink,
    user: User,
    player_profile_ids: tuple[UUID, ...] = (),
) -> Redemption:
    return await service.redeem(
        link.code, user_id=user.id, player_profile_ids=player_profile_ids, ctx=make_ctx()
    )


async def _rows[T](session: AsyncSession, model: type[T]) -> list[T]:
    async def query(inner: AsyncSession) -> list[T]:
        statement = select(model).execution_options(populate_existing=True)
        return list((await inner.execute(statement)).scalars())

    return await read(session, query)


async def _use_count(session: AsyncSession, link_id: UUID) -> int:
    async def query(inner: AsyncSession) -> int:
        statement = select(ShareLink.use_count).where(ShareLink.id == link_id)
        return (await inner.execute(statement)).scalar_one()

    return await read(session, query)


@mark.parametrize(
    argnames="is_readable",
    argvalues=(
        param(False, id="unavailable"),
        param(True, id="readable"),
    ),
)
async def test__register_from_camp__asks_the_reader_and_stays_unavailable(
    builder: ServiceBuilder, camp_reader: FakeCampSubmissionReader, is_readable: bool
) -> None:
    if is_readable:
        camp_reader.error = None
    submission_id = uuid7()

    with raises(DomainError) as refused:
        await builder.registration().register_from_camp(submission_id)

    assert refused.value.code is ErrorCode.NOT_AVAILABLE
    assert camp_reader.calls == [submission_id]
