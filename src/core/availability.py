"""Pure availability rules (no I/O), shared by the repository, service and Epic-02."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import time


@dataclass(frozen=True)
class Window:
    weekday: int
    start_time: time
    end_time: time
    is_available: bool = True


def check_conflict(windows: Sequence[Window], *, weekday: int, start: time, end: time) -> bool:
    """FR-042 (decision P2-D1). True when [start, end) overlaps an unavailable window or is not
    fully covered by the available windows of that weekday. Half-open, adjacent windows merge."""
    if start >= end:
        raise ValueError("start must be before end")
    same_day = [window for window in windows if window.weekday == weekday]
    if any(not w.is_available and w.start_time < end and start < w.end_time for w in same_day):
        return True
    covered_until = start
    for window in sorted((w for w in same_day if w.is_available), key=lambda w: w.start_time):
        if window.start_time > covered_until:
            break
        covered_until = max(covered_until, window.end_time)
        if covered_until >= end:
            return False
    return True


def has_overlap(windows: Sequence[Window]) -> bool:
    ordered = sorted(windows, key=lambda window: (window.weekday, window.start_time))
    return any(
        current.weekday == following.weekday and following.start_time < current.end_time
        for current, following in zip(ordered, ordered[1:], strict=False)
    )
