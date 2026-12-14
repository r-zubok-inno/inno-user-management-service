from datetime import UTC, datetime


class SystemClock:
    """The only place in the code base allowed to read the wall clock (BR-014)."""

    def now(self) -> datetime:
        return datetime.now(UTC)
