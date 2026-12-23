from datetime import timedelta

from pytest import fixture, mark, raises
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.errors import DomainError, ErrorCode
from src.core.pagination import PageRequest, decode_cursor
from src.core.security import PasswordHasher
from src.models.enums import ShareLinkEventKind, ShareLinkKind, UserStatus
from src.models.identity import User
from src.models.profiles import ShareLink, ShareLinkEvent
from src.services.factory import ServiceBuilder
from tests.fakes.clock import FrozenClock
from tests.helpers import (
    create_coach,
    create_share_link,
    create_trainer,
    make_ctx,
    read,
)

pytestmark = mark.integration


@fixture
async def trainer(db_session: AsyncSession, hasher: PasswordHasher) -> User:
    return await create_trainer(db_session, hasher)


async def test__share_link_service__static_link_has_no_expiry_or_use_limit(
    builder: ServiceBuilder, trainer: User
) -> None:
    link = await _create(builder, trainer, ShareLinkKind.PLAYER_STATIC)

    assert (len(link.code), link.expires_at, link.max_uses) == (22, None, None)
    assert (link.use_count, link.is_active, link.created_by) == (0, True, trainer.id)


async def test__share_link_service__coach_link_is_single_use_for_seven_days(
    builder: ServiceBuilder, trainer: User, clock: FrozenClock
) -> None:
    link = await _create(builder, trainer, ShareLinkKind.COACH_UNIQUE, "new@example.com")

    assert (link.max_uses, link.expires_at) == (1, clock.now() + timedelta(days=7))


async def test__share_link_service__active_coach_email_is_a_conflict_in_any_case(
    db_session: AsyncSession, builder: ServiceBuilder, trainer: User, hasher: PasswordHasher
) -> None:
    other = await create_trainer(db_session, hasher, email="o@example.com", slug="o")
    await create_coach(db_session, hasher, other, email="coach@example.com")

    with raises(DomainError) as raised:
        await _create(builder, trainer, ShareLinkKind.COACH_UNIQUE, "Coach@Example.com")

    assert raised.value.code is ErrorCode.COACH_ALREADY_ASSIGNED


async def test__share_link_service__deactivated_coach_can_be_invited_again(
    db_session: AsyncSession, builder: ServiceBuilder, trainer: User, hasher: PasswordHasher
) -> None:
    await create_coach(db_session, hasher, trainer, email="coach@example.com", is_active=False)

    link = await _create(builder, trainer, ShareLinkKind.COACH_UNIQUE, "coach@example.com")

    assert link.is_active


async def test__share_link_service__inactive_trainer_cannot_create_links(
    db_session: AsyncSession, builder: ServiceBuilder, hasher: PasswordHasher
) -> None:
    inactive = await create_trainer(db_session, hasher, status=UserStatus.INACTIVE)

    with raises(DomainError) as raised:
        await _create(builder, inactive, ShareLinkKind.PLAYER_STATIC)

    assert raised.value.code is ErrorCode.NOT_FOUND


async def test__share_link_service__preview_records_an_opened_event(
    db_session: AsyncSession, builder: ServiceBuilder, trainer: User
) -> None:
    link = await _create(builder, trainer, ShareLinkKind.PLAYER_STATIC)

    preview = await builder.share_links().preview(link.code, make_ctx())

    assert (preview.trainer_business_name, preview.trainer_slug) == ("Acme Tennis", "acme")
    assert await _events(db_session) == [(link.id, ShareLinkEventKind.OPENED, "ip-hash")]


@mark.parametrize("state", ["unknown", "inactive", "expired", "exhausted", "malformed"])
async def test__share_link_service__unusable_codes_share_one_error_and_record_nothing(
    db_session: AsyncSession,
    builder: ServiceBuilder,
    trainer: User,
    clock: FrozenClock,
    state: str,
) -> None:
    link = await create_share_link(
        db_session,
        trainer,
        kind=ShareLinkKind.COACH_UNIQUE,
        is_active=state != "inactive",
        use_count=1 if state == "exhausted" else 0,
        expires_at=clock.now() + timedelta(days=0 if state == "expired" else 1),
    )
    code = {"unknown": "x" * 22, "malformed": "a\x00b"}.get(state, link.code)

    with raises(DomainError) as raised:
        await builder.share_links().preview(code, make_ctx())

    assert raised.value.code is ErrorCode.SHARE_LINK_INVALID
    assert await _events(db_session) == []


async def test__share_link_service__link_of_an_inactive_trainer_is_invalid(
    db_session: AsyncSession, builder: ServiceBuilder, hasher: PasswordHasher
) -> None:
    inactive = await create_trainer(db_session, hasher, status=UserStatus.INACTIVE)
    link = await create_share_link(db_session, inactive)

    with raises(DomainError) as raised:
        await builder.share_links().preview(link.code, make_ctx())

    assert raised.value.code is ErrorCode.SHARE_LINK_INVALID


async def test__share_link_service__deactivation_is_tenant_scoped_and_idempotent(
    db_session: AsyncSession, builder: ServiceBuilder, trainer: User, hasher: PasswordHasher
) -> None:
    other = await create_trainer(db_session, hasher, email="o@example.com", slug="o")
    link = await _create(builder, trainer, ShareLinkKind.PLAYER_STATIC)
    service = builder.share_links()
    # A rollback expires ORM objects, so read the ids first.
    trainer_id, other_id, link_id = trainer.id, other.id, link.id

    with raises(DomainError) as foreign:
        await service.deactivate(other_id, link_id)
    await service.deactivate(trainer_id, link_id)
    await service.deactivate(trainer_id, link_id)
    rows, _ = await service.list_links(trainer_id, PageRequest(limit=10, after=None))

    assert foreign.value.code is ErrorCode.NOT_FOUND
    assert [row.is_active for row in rows] == [False]


async def test__share_link_service__list_is_tenant_scoped_filtered_and_paginated(
    db_session: AsyncSession, builder: ServiceBuilder, trainer: User, hasher: PasswordHasher
) -> None:
    other = await create_trainer(db_session, hasher, email="o@example.com", slug="o")
    first = await create_share_link(db_session, trainer)
    second = await create_share_link(db_session, trainer, is_active=False)
    coach = await create_share_link(db_session, trainer, kind=ShareLinkKind.COACH_UNIQUE)
    await create_share_link(db_session, other)
    service = builder.share_links()

    page_one, cursor = await service.list_links(trainer.id, PageRequest(limit=2, after=None))
    assert cursor is not None
    page_two, end = await service.list_links(
        trainer.id, PageRequest(limit=2, after=decode_cursor(cursor))
    )
    active_static, _ = await service.list_links(
        trainer.id,
        PageRequest(limit=10, after=None),
        kind=ShareLinkKind.PLAYER_STATIC,
        is_active=True,
    )

    assert {row.id for row in [*page_one, *page_two]} == {first.id, second.id, coach.id}
    assert (len(page_one), len(page_two), end) == (2, 1, None)
    assert [row.id for row in active_static] == [first.id]


async def _create(
    builder: ServiceBuilder, trainer: User, kind: ShareLinkKind, target_email: str | None = None
) -> ShareLink:
    return await builder.share_links().create(
        trainer_id=trainer.id, created_by=trainer.id, kind=kind, target_email=target_email
    )


async def _events(session: AsyncSession) -> list[tuple[object, ...]]:
    async def query(inner: AsyncSession) -> list[tuple[object, ...]]:
        rows = await inner.execute(
            select(ShareLinkEvent.share_link_id, ShareLinkEvent.kind, ShareLinkEvent.ip_hash)
        )
        return [tuple(row) for row in rows.all()]

    return await read(session, query)
