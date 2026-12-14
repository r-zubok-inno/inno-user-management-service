from datetime import UTC, datetime, timedelta

from src.core.clock import SystemClock
from tests.fakes.clock import FrozenClock

_START = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)


def test__frozen_clock__advances_by_delta() -> None:
    clock = FrozenClock(_START)

    clock.advance(timedelta(minutes=15, seconds=1))

    assert clock.now() == _START + timedelta(minutes=15, seconds=1)


def test__system_clock__returns_timezone_aware_utc() -> None:
    assert SystemClock().now().tzinfo is UTC
