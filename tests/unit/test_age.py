from datetime import date

from pytest import mark

from src.services.players import age_in_years

_TODAY = date(2026, 12, 14)


@mark.parametrize(
    ("birth_date", "expected"),
    [
        (date(2025, 12, 14), 1),  # first birthday today
        (date(2025, 12, 15), 0),  # one day short
        (date(2008, 12, 14), 18),
        (date(2007, 12, 14), 19),
        (date(2008, 12, 15), 17),
        (date(2028, 2, 29), -2),  # future
        (date(2024, 2, 29), 2),  # leap-day birthday, past it this year
    ],
)
def test__age_in_years__counts_completed_years(birth_date: date, expected: int) -> None:
    assert age_in_years(birth_date, _TODAY) == expected
