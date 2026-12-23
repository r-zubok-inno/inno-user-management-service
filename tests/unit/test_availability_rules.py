from datetime import time

from pytest import mark, raises

from src.core.availability import Window, check_conflict, has_overlap

_MONDAY = 0
_WINDOW_16_18 = [Window(_MONDAY, time(16, 0), time(18, 0))]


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
    assert check_conflict(_WINDOW_16_18, weekday=_MONDAY, start=start, end=end) is conflict


def test__check_conflict__other_weekday_and_empty_week_conflict() -> None:
    assert check_conflict(_WINDOW_16_18, weekday=1, start=time(16, 0), end=time(17, 0)) is True
    assert check_conflict([], weekday=_MONDAY, start=time(16, 0), end=time(17, 0)) is True


def test__check_conflict__adjacent_available_windows_merge() -> None:
    windows = [Window(_MONDAY, time(10, 0), time(12, 0)), Window(_MONDAY, time(12, 0), time(14, 0))]

    assert check_conflict(windows, weekday=_MONDAY, start=time(11, 0), end=time(13, 0)) is False


def test__check_conflict__unavailable_window_wins_inside_an_available_one() -> None:
    windows = [
        Window(_MONDAY, time(10, 0), time(18, 0)),
        Window(_MONDAY, time(12, 0), time(13, 0), is_available=False),
    ]

    assert check_conflict(windows, weekday=_MONDAY, start=time(12, 30), end=time(14, 0)) is True
    assert check_conflict(windows, weekday=_MONDAY, start=time(13, 0), end=time(14, 0)) is False


def test__check_conflict__empty_slot_is_a_programming_error() -> None:
    with raises(ValueError):
        check_conflict(_WINDOW_16_18, weekday=_MONDAY, start=time(16, 0), end=time(16, 0))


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
