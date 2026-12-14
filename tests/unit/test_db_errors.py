from pytest import mark
from sqlalchemy.exc import IntegrityError

from src.core.errors import ErrorCode
from src.db.errors import translate_integrity_error


@mark.parametrize(
    ("constraint", "expected"),
    [
        ("uq_users_email", ErrorCode.EMAIL_TAKEN),
        ("uq_users_username", ErrorCode.USERNAME_TAKEN),
        ("uq_trainer_profiles_slug", ErrorCode.SLUG_TAKEN),
        ("uq_coach_one_active_trainer", ErrorCode.COACH_ALREADY_ASSIGNED),
        ("ex_availability_no_overlap", ErrorCode.OVERLAPPING_WINDOWS),
        ("ck_availability_windows_time_order", ErrorCode.VALIDATION_ERROR),
    ],
)
def test__translate_integrity_error__maps_known_constraints(
    constraint: str, expected: ErrorCode
) -> None:
    original = Exception(f'duplicate key value violates unique constraint "{constraint}"')

    error = translate_integrity_error(IntegrityError("INSERT", {}, original))

    assert error is not None
    assert error.code is expected


def test__translate_integrity_error__unknown_constraint_is_not_translated() -> None:
    original = Exception('violates foreign key constraint "fk_something"')

    assert translate_integrity_error(IntegrityError("INSERT", {}, original)) is None


def test__translate_integrity_error__message_never_echoes_row_values() -> None:
    original = Exception(
        'duplicate key value violates unique constraint "uq_users_email"\n'
        "DETAIL: Key (email)=(someone@example.com) already exists."
    )

    error = translate_integrity_error(IntegrityError("INSERT", {}, original))

    assert error is not None
    assert "someone@example.com" not in error.message


def test__translate_integrity_error__prefers_structured_constraint_name() -> None:
    driver_error = Exception("message in another locale")
    driver_error.constraint_name = "uq_users_email"  # type: ignore[attr-defined]
    original = Exception("localised text without the quoted name")
    original.__cause__ = driver_error

    error = translate_integrity_error(IntegrityError("INSERT", {}, original))

    assert error is not None
    assert error.code is ErrorCode.EMAIL_TAKEN
