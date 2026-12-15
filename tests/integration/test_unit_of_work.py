from datetime import time
from uuid import uuid4

from pytest import mark, param, raises
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from src.core.errors import DomainError, ErrorCode
from src.core.ports import JobName
from src.db.session import UnitOfWork
from tests.fakes.queue import InMemoryJobQueue

pytestmark = mark.integration


async def test__unit_of_work__flushes_jobs_after_commit(migrated_engine: AsyncEngine) -> None:
    queue = InMemoryJobQueue()
    async with AsyncSession(migrated_engine) as session:
        uow = UnitOfWork(session, queue)
        async with uow.begin():
            await session.execute(text("SELECT 1"))
            queue.enqueue_after_commit(JobName.SEND_PASSWORD_RESET, job_id="j1", ott_id="o1")
            assert queue.sent == []

    assert [job.job_id for job in queue.sent] == ["j1"]


async def test__unit_of_work__discards_jobs_on_rollback(migrated_engine: AsyncEngine) -> None:
    queue = InMemoryJobQueue()
    async with AsyncSession(migrated_engine) as session:
        uow = UnitOfWork(session, queue)
        with raises(RuntimeError):
            async with uow.begin():
                queue.enqueue_after_commit(JobName.SEND_PASSWORD_RESET, job_id="j1", ott_id="o1")
                raise RuntimeError("boom")

    assert queue.sent == []
    assert queue.pending == []


async def test__unit_of_work__translates_unique_violation_and_discards_jobs(
    migrated_engine: AsyncEngine,
) -> None:
    queue = InMemoryJobQueue()
    insert = text(
        "INSERT INTO users (id, email, password_hash, role, status) "
        "VALUES (gen_random_uuid(), 'dup@example.com', 'x', 'player', 'active')"
    )

    async with AsyncSession(migrated_engine) as session:
        uow = UnitOfWork(session, queue)
        with raises(DomainError) as raised:
            async with uow.begin():
                queue.enqueue_after_commit(JobName.SEND_PASSWORD_RESET, job_id="j1", ott_id="o1")
                await session.execute(insert)
                await session.execute(insert)

    assert raised.value.code is ErrorCode.EMAIL_TAKEN
    assert queue.sent == []
    assert queue.pending == []


_INSERT_WINDOW = text(
    "INSERT INTO availability_windows (id, subject_type, subject_id, weekday, start_time, "
    "end_time) VALUES (gen_random_uuid(), 'player', :subject, 1, :start, :end)"
)
_INSERT_TRAINER_USER = text(
    "INSERT INTO users (id, email, password_hash, role, status) "
    "VALUES (:id, :email, 'x', 'trainer', 'active')"
)
_INSERT_COACH = text(
    "INSERT INTO coach_profiles (id, user_id, trainer_id, is_active) "
    "VALUES (gen_random_uuid(), :coach, :trainer, true)"
)


@mark.parametrize(
    ("windows", "expected"),
    [
        param(
            [("10:00", "12:00"), ("11:00", "13:00")],
            ErrorCode.OVERLAPPING_WINDOWS,
            id="exclusion",
        ),
        param(
            [("12:00", "10:00")],
            ErrorCode.VALIDATION_ERROR,
            id="check",
        ),
    ],
)
async def test__unit_of_work__translates_exclusion_and_check_violations(
    migrated_engine: AsyncEngine, windows: list[tuple[str, str]], expected: ErrorCode
) -> None:
    subject = uuid4()

    async with AsyncSession(migrated_engine) as session:
        uow = UnitOfWork(session, InMemoryJobQueue())
        with raises(DomainError) as raised:
            async with uow.begin():
                for start, end in windows:
                    await session.execute(
                        _INSERT_WINDOW,
                        {
                            "subject": subject,
                            "start": time.fromisoformat(start),
                            "end": time.fromisoformat(end),
                        },
                    )

    assert raised.value.code is expected


async def test__unit_of_work__translates_partial_unique_index_violation(
    migrated_engine: AsyncEngine,
) -> None:
    coach, trainer_a, trainer_b = uuid4(), uuid4(), uuid4()

    async with AsyncSession(migrated_engine) as session:
        uow = UnitOfWork(session, InMemoryJobQueue())
        with raises(DomainError) as raised:
            async with uow.begin():
                for user_id, name in ((coach, "coach"), (trainer_a, "ta"), (trainer_b, "tb")):
                    await session.execute(
                        _INSERT_TRAINER_USER, {"id": user_id, "email": f"{name}@uow.example.com"}
                    )
                for trainer_id, slug in ((trainer_a, "uow-a"), (trainer_b, "uow-b")):
                    await session.execute(
                        text(
                            "INSERT INTO trainer_profiles (user_id, business_name, slug) "
                            "VALUES (:id, 'b', :slug)"
                        ),
                        {"id": trainer_id, "slug": slug},
                    )
                await session.execute(_INSERT_COACH, {"coach": coach, "trainer": trainer_a})
                await session.execute(_INSERT_COACH, {"coach": coach, "trainer": trainer_b})

    assert raised.value.code is ErrorCode.COACH_ALREADY_ASSIGNED
