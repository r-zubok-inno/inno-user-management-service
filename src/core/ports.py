from datetime import datetime
from enum import StrEnum
from typing import Protocol


class Clock(Protocol):
    def now(self) -> datetime: ...


class JobName(StrEnum):
    SEND_PASSWORD_RESET = "send_password_reset"
    SEND_VERIFICATION_EMAIL = "send_verification_email"


class JobQueue(Protocol):
    """Buffers jobs until the surrounding transaction commits (BR-015, architect section 4)."""

    def enqueue_after_commit(self, job: JobName, *, job_id: str, **kwargs: str | int) -> None: ...

    async def flush(self) -> None: ...

    def discard(self) -> None: ...


class EmailTemplate(StrEnum):
    PASSWORD_RESET = "password_reset"
    EMAIL_VERIFICATION = "email_verification"


class EmailDeliveryError(Exception):
    """Raised by an EmailSender when delivery failed and a retry may succeed."""


class EmailSender(Protocol):
    async def send(self, *, to: str, template: EmailTemplate, link: str) -> None: ...
