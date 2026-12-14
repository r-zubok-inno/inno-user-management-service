from src.core.ports import JobName
from tests.fakes.queue import InMemoryJobQueue, QueuedJob


async def test__job_queue_fake__flush_moves_pending_to_sent() -> None:
    queue = InMemoryJobQueue()
    queue.enqueue_after_commit(JobName.SEND_PASSWORD_RESET, job_id="j1", ott_id="o1")

    assert queue.sent == []
    await queue.flush()

    assert queue.sent == [QueuedJob(JobName.SEND_PASSWORD_RESET, "j1", {"ott_id": "o1"})]


async def test__job_queue_fake__discard_drops_pending() -> None:
    queue = InMemoryJobQueue()
    queue.enqueue_after_commit(JobName.SEND_PASSWORD_RESET, job_id="j1", ott_id="o1")

    queue.discard()
    await queue.flush()

    assert queue.sent == []
