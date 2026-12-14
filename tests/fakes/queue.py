from dataclasses import dataclass, field

from src.core.ports import JobName


@dataclass(frozen=True)
class QueuedJob:
    job: JobName
    job_id: str
    kwargs: dict[str, str | int]


@dataclass
class InMemoryJobQueue:
    pending: list[QueuedJob] = field(default_factory=list)
    sent: list[QueuedJob] = field(default_factory=list)

    def enqueue_after_commit(self, job: JobName, *, job_id: str, **kwargs: str | int) -> None:
        self.pending.append(QueuedJob(job, job_id, dict(kwargs)))

    async def flush(self) -> None:
        self.sent.extend(self.pending)
        self.pending.clear()

    def discard(self) -> None:
        self.pending.clear()
