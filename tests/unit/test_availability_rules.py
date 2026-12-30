from datetime import datetime, time
from zoneinfo import ZoneInfo

from pytest import mark, raises

from src.core.availability import Window, has_overlap
from src.services.availability import AvailabilitySchedule, AvailabilityService

_UTC = ZoneInfo("UTC")
_NEW_YORK = ZoneInfo("America/New_York")  # UTC-5 on the date below
_MONDAY = 0
_WINDOW_16_18 = AvailabilitySchedule("UTC", [Window(_MONDAY, time(16, 0), time(18, 0))])


@mark.parametrize(
    ("start", "end", "conflict"),
    [
        (time(15, 59), time(16, 0), True),  # ends where the window starts
        (time(15, 59), time(16, 1), True),  # sticks out by one minute on the left
        (time(16, 0), time(17, 0), False),  # starts exactly at the window start
        (time(17, 0), time(18, 0), False),  # ends exactly at the window end
        (time(17, 59), time(18, 1), True),  # sticks out by one minute on the right
        (time(18, 0), time(18, 1), True),  # starts where the window ends
    ],
)
def test__check_conflict__minute_boundaries_of_a_16_to_18_window(
    start: time, end: time, conflict: bool
) -> None:
    assert AvailabilityService.check_conflict(_WINDOW_16_18, _at(start), _at(end)) is conflict


@mark.parametrize(
    ("start", "end", "conflict"),
    [
        (time(8, 0), time(10, 0), False),  # 16:00-18:00 in Minsk
        (time(16, 0), time(18, 0), True),  # same wall clock, other instant
    ],
)
def test__check_conflict__event_in_another_zone(start: time, end: time, conflict: bool) -> None:
    schedule = AvailabilitySchedule("Europe/Minsk", _WINDOW_16_18.windows)

    found = AvailabilityService.check_conflict(schedule, _at(start, _NEW_YORK), _at(end, _NEW_YORK))

    assert found is conflict


def test__check_conflict__window_day_follows_the_profile_zone() -> None:
    # Tuesday 01:00-02:00 in Minsk is Monday 17:00-18:00 in New York.
    schedule = AvailabilitySchedule("Europe/Minsk", [Window(1, time(1, 0), time(2, 0))])

    found = AvailabilityService.check_conflict(
        schedule, _at(time(17, 0), _NEW_YORK), _at(time(18, 0), _NEW_YORK)
    )

    assert found is False


def test__check_conflict__adjacent_windows_merge_and_unavailable_wins() -> None:
    schedule = AvailabilitySchedule(
        "UTC",
        [
            Window(_MONDAY, time(10, 0), time(12, 0)),
            Window(_MONDAY, time(12, 0), time(18, 0)),
            Window(_MONDAY, time(13, 0), time(14, 0), is_available=False),
        ],
    )

    assert AvailabilityService.check_conflict(schedule, _at(time(11)), _at(time(13))) is False
    assert AvailabilityService.check_conflict(schedule, _at(time(11)), _at(time(13, 30))) is True


def test__check_conflict__empty_week_conflicts() -> None:
    empty = AvailabilitySchedule("UTC", [])

    assert AvailabilityService.check_conflict(empty, _at(time(16)), _at(time(17))) is True


def test__check_conflict__rejects_empty_and_naive_slots() -> None:
    with raises(ValueError):
        AvailabilityService.check_conflict(_WINDOW_16_18, _at(time(16)), _at(time(16)))
    with raises(ValueError):
        AvailabilityService.check_conflict(
            _WINDOW_16_18, datetime(2026, 12, 14, 16), datetime(2026, 12, 14, 17)
        )


@mark.parametrize(
    ("second", "expected"),
    [((time(11, 59), time(13, 0)), True), ((time(12, 0), time(13, 0)), False)],
)
def test__has_overlap__is_half_open(second: tuple[time, time], expected: bool) -> None:
    windows = [Window(1, time(10, 0), time(12, 0)), Window(1, *second)]

    assert has_overlap(windows) is expected


def test__has_overlap__other_weekdays_never_overlap() -> None:
    windows = [Window(1, time(10, 0), time(12, 0)), Window(2, time(10, 0), time(12, 0))]

    assert has_overlap(windows) is False


def _at(clock_time: time, zone: ZoneInfo = _UTC) -> datetime:
    return datetime.combine(datetime(2026, 12, 14).date(), clock_time, zone)  # a Monday
