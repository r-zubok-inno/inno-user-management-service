"""The refresh token purge next to live row locks, on real committed transactions."""

from asyncio import wait_for
from datetime import timedelta
from uuid import uuid4, uuid7

from pytest import mark
from pytest_mock import MockerFixture
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from src.core.config import Settings
from src.core.security import PasswordHasher, hash_token
from src.jobs.identity_jobs import purge_expired_tokens
from src.models.identity import RefreshToken
from src.repositories.refresh_tokens import RefreshTokenRepository
from tests.conftest import START
from tests.fakes.clock import FrozenClock
from tests.helpers import create_user

pytestmark = mark.integration

_TIMEOUT_SECONDS = 5


@mark.parametrize(
    ("locked", "expected_left"),
    [
        # A locked row is skipped; its predecessor is still deleted.
        ("successor", ["successor"]),
        # Nulling `successor_id` would wait for the predecessor, so the successor stays too.
        ("predecessor", ["predecessor", "successor"]),
    ],
)
async def test__purge_expired__never_waits_for_a_locked_row(
    migrated_engine: AsyncEngine,
    clean_committed_data: None,
    hasher: PasswordHasher,
    locked: str,
    expected_left: list[str],
) -> None:
    async with AsyncSession(migrated_engine, expire_on_commit=False) as session:
        user = await create_user(session, hasher)
        rows = {
            name: RefreshToken(
                id=uuid7(),
                user_id=user.id,
                family_id=uuid4(),
                token_hash=hash_token(name),
                expires_at=START - timedelta(days=9),
            )
            for name in ("successor", "predecessor")
        }
        async with session.begin():
            session.add(rows["successor"])
            await session.flush()
            rows["predecessor"].successor_id = rows["successor"].id
            session.add(rows["predecessor"])

    async with (
        AsyncSession(migrated_engine) as holder,
        AsyncSession(migrated_engine) as purger,
        holder.begin(),
        purger.begin(),
    ):
        held = select(RefreshToken.id).where(RefreshToken.id == rows[locked].id)
        await holder.execute(held.with_for_update())
        purge = RefreshTokenRepository(purger).purge_expired(START, 500)
        await wait_for(purge, _TIMEOUT_SECONDS)

    async with AsyncSession(migrated_engine) as session:
        left = set((await session.execute(select(RefreshToken.token_hash))).scalars())
    assert left == {hash_token(name) for name in expected_left}


@mark.parametrize(
    "batch_size",
    [
        # A short batch next to the blocked successor must not end the run.
        2,
        # The blocked successor fills the batch: nothing is deleted, so the run must end.
        1,
    ],
)
async def test__purge_expired_tokens__locked_predecessor_does_not_end_or_hang_the_run(
    migrated_engine: AsyncEngine,
    clean_committed_data: None,
    hasher: PasswordHasher,
    settings: Settings,
    clock: FrozenClock,
    mocker: MockerFixture,
    batch_size: int,
) -> None:
    mocker.patch(
        "src.jobs.identity_jobs._PURGE_BATCH",
        batch_size,
    )
    free_names = [f"free{number}" for number in range(5)] if batch_size > 1 else []
    async with AsyncSession(migrated_engine, expire_on_commit=False) as session:
        user = await create_user(session, hasher)
        rows = {
            name: RefreshToken(
                id=uuid7(),
                user_id=user.id,
                family_id=uuid4(),
                token_hash=hash_token(name),
                expires_at=clock.now() - timedelta(days=9),
            )
            for name in ("successor", "predecessor", *free_names)
        }
        async with session.begin():
            # Inserted first, so every batch selects it again.
            session.add(rows["successor"])
            await session.flush()
            rows["predecessor"].successor_id = rows["successor"].id
            session.add_all(rows.values())

    sessions = async_sessionmaker(migrated_engine, expire_on_commit=False)
    async with AsyncSession(migrated_engine) as holder, holder.begin():
        held = select(RefreshToken.id).where(RefreshToken.id == rows["predecessor"].id)
        await holder.execute(held.with_for_update())
        purge = purge_expired_tokens(
            {"session_factory": sessions, "settings": settings, "clock": clock}
        )
        await wait_for(purge, _TIMEOUT_SECONDS)

    async with AsyncSession(migrated_engine) as session:
        left = set((await session.execute(select(RefreshToken.token_hash))).scalars())
    assert left == {hash_token("successor"), hash_token("predecessor")}
