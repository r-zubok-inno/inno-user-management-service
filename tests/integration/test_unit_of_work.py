from pytest import mark, raises
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from src.core.errors import DomainError, ErrorCode
from src.core.ports import JobName
from src.db.session import UnitOfWork
from tests.fakes.queue import InMemoryJobQueue

pytestmark = mark.integration


async def test__unit_of_work__flushes_jobs_after_commit(raw_engine: AsyncEngine) -> None:
    queue = InMemoryJobQueue()
    async with AsyncSession(raw_engine) as session:
        uow = UnitOfWork(session, queue)
        async with uow.begin():
            await session.execute(text("SELECT 1"))
            queue.enqueue_after_commit(JobName.SEND_PASSWORD_RESET, job_id="j1", ott_id="o1")
            assert queue.sent == []

    assert [job.job_id for job in queue.sent] == ["j1"]


async def test__unit_of_work__discards_jobs_on_rollback(raw_engine: AsyncEngine) -> None:
    queue = InMemoryJobQueue()
    async with AsyncSession(raw_engine) as session:
        uow = UnitOfWork(session, queue)
        with raises(RuntimeError):
            async with uow.begin():
                queue.enqueue_after_commit(JobName.SEND_PASSWORD_RESET, job_id="j1", ott_id="o1")
                raise RuntimeError("boom")

    assert queue.sent == []
    assert queue.pending == []


async def test__unit_of_work__translates_unique_violation_and_discards_jobs(
    raw_engine: AsyncEngine,
) -> None:
    queue = InMemoryJobQueue()
    insert = text(
        "INSERT INTO users (id, email, password_hash, role, status) "
        "VALUES (gen_random_uuid(), 'dup@example.com', 'x', 'player', 'active')"
    )

    async with AsyncSession(raw_engine) as session:
        uow = UnitOfWork(session, queue)
        with raises(DomainError) as raised:
            async with uow.begin():
                queue.enqueue_after_commit(JobName.SEND_PASSWORD_RESET, job_id="j1", ott_id="o1")
                await session.execute(insert)
                await session.execute(insert)

    assert raised.value.code is ErrorCode.EMAIL_TAKEN
    assert queue.sent == []
    assert queue.pending == []
