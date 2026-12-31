"""Availability value types and pure rules (no I/O), shared by the repository and service."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import time


@dataclass(frozen=True)
class Window:
    weekday: int
    start_time: time
    end_time: time
    is_available: bool = True


def has_overlap(windows: Sequence[Window]) -> bool:
    ordered = sorted(windows, key=lambda window: (window.weekday, window.start_time))
    return any(
        current.weekday == following.weekday and following.start_time < current.end_time
        for current, following in zip(ordered, ordered[1:], strict=False)
    )
