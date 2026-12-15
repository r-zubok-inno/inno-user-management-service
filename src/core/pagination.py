from base64 import urlsafe_b64decode, urlsafe_b64encode
from binascii import Error as Base64Error
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from json import JSONDecodeError, dumps, loads
from uuid import UUID

from src.core.errors import DomainError, ErrorCode, ErrorDetailData

DEFAULT_LIMIT = 50
MAX_LIMIT = 200


@dataclass(frozen=True)
class Cursor:
    created_at: datetime
    id: UUID


@dataclass(frozen=True)
class PageRequest:
    limit: int
    after: Cursor | None

    @property
    def fetch_size(self) -> int:
        """One extra row lets `build_page` tell whether a next page exists."""
        return self.limit + 1


def encode_cursor(cursor: Cursor) -> str:
    raw = dumps({"c": cursor.created_at.isoformat(), "i": str(cursor.id)}, separators=(",", ":"))
    return urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def decode_cursor(raw: str) -> Cursor:
    try:
        data = loads(urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
        created_at = datetime.fromisoformat(data["c"])
        if created_at.tzinfo is None:
            # A naive value would be compared to timestamptz in the session time zone.
            raise ValueError("cursor timestamp must be timezone-aware")
        return Cursor(created_at, UUID(data["i"]))
    except (Base64Error, JSONDecodeError, KeyError, TypeError, ValueError) as exc:
        raise DomainError(
            ErrorCode.VALIDATION_ERROR,
            "Invalid cursor.",
            details=[ErrorDetailData("cursor", "Invalid cursor.", "invalid_cursor")],
        ) from exc


def build_page[T](
    rows: Sequence[T], limit: int, *, key: Callable[[T], Cursor]
) -> tuple[list[T], str | None]:
    items = list(rows[:limit])
    next_cursor = encode_cursor(key(items[-1])) if len(rows) > limit else None
    return items, next_cursor
