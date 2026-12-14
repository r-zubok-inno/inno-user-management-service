from dataclasses import dataclass
from typing import Any, cast

from arq.connections import ArqRedis
from redis.exceptions import RedisError
from structlog import get_logger

from src.core.ports import JobName

_logger = get_logger(__name__)


@dataclass(frozen=True)
class _PendingJob:
    job: JobName
    job_id: str
    kwargs: dict[str, str | int]


class ArqJobQueue:
    """Per-request buffer in front of ARQ. Only this module and src/jobs import `arq`."""

    def __init__(self, pool: ArqRedis) -> None:
        self._pool = pool
        self._pending: list[_PendingJob] = []

    def enqueue_after_commit(self, job: JobName, *, job_id: str, **kwargs: str | int) -> None:
        self._pending.append(_PendingJob(job, job_id, dict(kwargs)))

    async def flush(self) -> None:
        pending, self._pending = self._pending, []
        for item in pending:
            try:
                await self._pool.enqueue_job(
                    item.job.value, _job_id=item.job_id, **cast("dict[str, Any]", item.kwargs)
                )
            except RedisError, OSError:
                # Known gap: an outage after commit loses the job; users can re-trigger the email.
                _logger.error("job.enqueue_failed", job=item.job.value, job_id=item.job_id)

    def discard(self) -> None:
        self._pending.clear()
