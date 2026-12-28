from dataclasses import dataclass, field
from uuid import UUID

from src.core.errors import DomainError, ErrorCode


@dataclass
class FakeCampSubmissionReader:
    """Records the question and answers like the stub unless `error` is cleared."""

    calls: list[UUID] = field(default_factory=list)
    error: Exception | None = field(
        default_factory=lambda: DomainError(ErrorCode.NOT_AVAILABLE, "no camps")
    )

    async def ensure_readable(self, submission_id: UUID) -> None:
        self.calls.append(submission_id)
        if self.error is not None:
            raise self.error
