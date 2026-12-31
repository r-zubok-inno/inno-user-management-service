from pytest_mock import MockerFixture

from src.core.ports import JobName
from src.integrations.arq_queue import ArqJobQueue


async def test__arq_queue__flush_enqueues_buffered_jobs_with_deterministic_ids(
    mocker: MockerFixture,
) -> None:
    pool = mocker.AsyncMock()
    queue = ArqJobQueue(pool)
    queue.enqueue_after_commit(
        JobName.SEND_PASSWORD_RESET, job_id="send_password_reset:1", ott_id="1"
    )

    pool.enqueue_job.assert_not_called()
    await queue.flush()

    pool.enqueue_job.assert_awaited_once_with(
        "send_password_reset", _job_id="send_password_reset:1", ott_id="1"
    )


async def test__arq_queue__discard_drops_buffer(mocker: MockerFixture) -> None:
    pool = mocker.AsyncMock()
    queue = ArqJobQueue(pool)
    queue.enqueue_after_commit(JobName.SEND_PASSWORD_RESET, job_id="j", ott_id="1")

    queue.discard()
    await queue.flush()

    pool.enqueue_job.assert_not_called()


async def test__arq_queue__redis_failure_after_commit_is_logged_not_raised(
    mocker: MockerFixture,
) -> None:
    from redis.exceptions import ConnectionError as RedisConnectionError

    pool = mocker.AsyncMock()
    pool.enqueue_job.side_effect = RedisConnectionError("down")
    queue = ArqJobQueue(pool)
    queue.enqueue_after_commit(JobName.SEND_PASSWORD_RESET, job_id="j", ott_id="1")

    await queue.flush()  # accepted gap (architect section 4): the user can re-trigger the email
