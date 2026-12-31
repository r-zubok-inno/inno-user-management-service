from pytest import mark

from src.services.erasure import _redact_emails

_EMAIL = "ann@example.com"


@mark.parametrize(
    ("reason", "expected"),
    [
        ("from Ann@Example.com.", "from [erased email]."),
        ("<ann@example.com>, twice ann@example.com", "<[erased email]>, twice [erased email]"),
        ("joann@example.com", "joann@example.com"),
        ("jo.ann@example.com", "jo.ann@example.com"),
        ("ann@example.com.au", "ann@example.com.au"),
    ],
)
def test__redact_emails__replaces_whole_addresses_only(reason: str, expected: str) -> None:
    assert _redact_emails(reason, [_EMAIL]) == expected


def test__redact_emails__fits_the_reason_column() -> None:
    reason = "x" * 490 + " a@b.co"

    assert len(_redact_emails(reason, ["a@b.co"])) == 500
