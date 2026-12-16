from datetime import date

from src.core.security import erasure_email_hash, hmac_hash
from src.repositories.admin import like_pattern
from src.services.erasure import add_years


def test__like_pattern__escapes_wildcards_and_wraps() -> None:
    assert like_pattern("50%_a\\b") == "%50\\%\\_a\\\\b%"


def test__add_years__handles_leap_day() -> None:
    assert add_years(date(2028, 2, 29), 7) == date(2035, 2, 28)
    assert add_years(date(2026, 12, 15), 7) == date(2033, 12, 15)


def test__erasure_email_hash__is_stable_case_insensitive_input_and_key_separated() -> None:
    salt = "s" * 16

    first = erasure_email_hash("Parent@Example.com", salt)

    assert first == erasure_email_hash("parent@example.com", salt)
    assert first != hmac_hash("parent@example.com", salt)  # not the IP/UA key (D-06)
    assert len(first) == 64
