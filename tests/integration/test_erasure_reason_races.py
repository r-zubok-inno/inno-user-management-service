"""Concurrent erasures must neither undo, miss nor deadlock each other."""

from asyncio import Event
from collections.abc import Sequence
from datetime import UTC, datetime
from uuid import UUID, uuid7

from pytest import mark
from pytest_mock import MockerFixture
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from src.core.security import PasswordHasher
from src.models.enums import UserStatus
from src.models.identity import ImpersonationSession, UserErasure, UserStatusChange
from src.repositories.erasure import ErasureRepository
from src.services.factory import ServiceBuilder, ServiceDeps
from tests.fakes.queue import InMemoryJobQueue
from tests.helpers import create_admin, create_user, interleave, make_ctx

pytestmark = mark.integration

_FIRST_EMAIL = "first.erased@example.com"
_SECOND_EMAIL = "second.erased@example.com"


async def test__erase__concurrent_erasures_both_redact_a_shared_reason(
    migrated_engine: AsyncEngine,
    clean_committed_data: None,
    hasher: PasswordHasher,
    service_deps: ServiceDeps,
    job_queue: InMemoryJobQueue,
    mocker: MockerFixture,
) -> None:
    expected_reason = "duplicate of [erased email] and [erased email]"
    async with AsyncSession(migrated_engine, expire_on_commit=False) as setup:
        admin = await create_admin(setup, hasher)
        first = await create_user(setup, hasher, email=_FIRST_EMAIL)
        second = await create_user(setup, hasher, email=_SECOND_EMAIL)
        third = await create_user(setup, hasher, email="third@example.com")
        async with setup.begin():
            setup.add(
                UserStatusChange(
                    user_id=third.id,
                    from_status=UserStatus.ACTIVE,
                    to_status=UserStatus.INACTIVE,
                    reason=f"duplicate of {_FIRST_EMAIL} and {_SECOND_EMAIL}",
                    actor_user_id=admin.id,
                    occurred_at=datetime.now(UTC),
                )
            )
    reached, release = Event(), Event()
    _pause_first_erasure(mocker, reached=reached, release=release)
    async with (
        AsyncSession(migrated_engine, expire_on_commit=False) as first_eraser,
        AsyncSession(migrated_engine, expire_on_commit=False) as second_eraser,
    ):
        erase_first, erase_second = (
            ServiceBuilder(session=session, queue=job_queue, deps=service_deps)
            .admin()
            .erase(admin_id=admin.id, user_id=user_id, reason=None, ctx=make_ctx())
            for session, user_id in ((first_eraser, first.id), (second_eraser, second.id))
        )
        await interleave(erase_first, erase_second, reached=reached, release=release)

    async with AsyncSession(migrated_engine) as check:
        reason = (
            await check.execute(
                select(UserStatusChange.reason).where(UserStatusChange.user_id == third.id)
            )
        ).scalar_one()

    assert reason == expected_reason


async def test__erase__concurrent_erasures_with_crossed_reasons_do_not_deadlock(
    migrated_engine: AsyncEngine,
    clean_committed_data: None,
    hasher: PasswordHasher,
    service_deps: ServiceDeps,
    job_queue: InMemoryJobQueue,
    mocker: MockerFixture,
) -> None:
    async with AsyncSession(migrated_engine, expire_on_commit=False) as setup:
        admin = await create_admin(setup, hasher)
        first = await create_user(setup, hasher, email=_FIRST_EMAIL)
        second = await create_user(setup, hasher, email=_SECOND_EMAIL)
        third = await create_user(setup, hasher, email="third@example.com")
        async with setup.begin():
            setup.add_all(
                (
                    UserStatusChange(
                        user_id=first.id,
                        from_status=UserStatus.ACTIVE,
                        to_status=UserStatus.INACTIVE,
                        reason=f"duplicate of {_SECOND_EMAIL}",
                        actor_user_id=admin.id,
                        occurred_at=datetime.now(UTC),
                    ),
                    ImpersonationSession(
                        id=uuid7(),
                        admin_user_id=admin.id,
                        target_user_id=third.id,
                        family_id=uuid7(),
                        reason=f"compare {_FIRST_EMAIL} and {_SECOND_EMAIL}",
                        started_at=datetime.now(UTC),
                        expires_at=datetime.now(UTC),
                        ended_at=datetime.now(UTC),
                    ),
                )
            )
    reached, release = Event(), Event()
    _pause_first_erasure(mocker, reached=reached, release=release)
    async with (
        AsyncSession(migrated_engine, expire_on_commit=False) as first_eraser,
        AsyncSession(migrated_engine, expire_on_commit=False) as second_eraser,
    ):
        erase_first, erase_second = (
            ServiceBuilder(session=session, queue=job_queue, deps=service_deps)
            .admin()
            .erase(admin_id=admin.id, user_id=user_id, reason=None, ctx=make_ctx())
            for session, user_id in ((first_eraser, first.id), (second_eraser, second.id))
        )
        await interleave(erase_first, erase_second, reached=reached, release=release)

    async with AsyncSession(migrated_engine) as check:
        reason = (await check.execute(select(ImpersonationSession.reason))).scalar_one()

    assert reason == "compare [erased email] and [erased email]"


async def test__erase__concurrent_erasure_redacts_the_other_ledger_reason(
    migrated_engine: AsyncEngine,
    clean_committed_data: None,
    hasher: PasswordHasher,
    service_deps: ServiceDeps,
    job_queue: InMemoryJobQueue,
    mocker: MockerFixture,
) -> None:
    async with AsyncSession(migrated_engine, expire_on_commit=False) as setup:
        admin = await create_admin(setup, hasher)
        first = await create_user(setup, hasher, email=_FIRST_EMAIL)
        second = await create_user(setup, hasher, email=_SECOND_EMAIL)
    reached, release = Event(), Event()
    _pause_first_erasure(mocker, reached=reached, release=release)
    async with (
        AsyncSession(migrated_engine, expire_on_commit=False) as first_eraser,
        AsyncSession(migrated_engine, expire_on_commit=False) as second_eraser,
    ):
        erase_first, erase_second = (
            ServiceBuilder(session=session, queue=job_queue, deps=service_deps)
            .admin()
            .erase(admin_id=admin.id, user_id=user_id, reason=reason, ctx=make_ctx())
            for session, user_id, reason in (
                (first_eraser, first.id, f"duplicate of {_SECOND_EMAIL}"),
                (second_eraser, second.id, None),
            )
        )
        await interleave(erase_first, erase_second, reached=reached, release=release)

    async with AsyncSession(migrated_engine) as check:
        reason = (
            await check.execute(
                select(UserErasure.reason).where(UserErasure.original_user_id == first.id)
            )
        ).scalar_one()

    assert reason == "duplicate of [erased email]"


def _pause_first_erasure(mocker: MockerFixture, *, reached: Event, release: Event) -> None:
    """Parks the first erasure after it has rewritten the reasons and before it commits."""
    original = ErasureRepository.delete_email_history

    async def _paused(erasure: ErasureRepository, user_ids: Sequence[UUID]) -> None:
        if not reached.is_set():
            reached.set()
            await release.wait()
        await original(erasure, user_ids)

    mocker.patch.object(ErasureRepository, "delete_email_history", _paused)
