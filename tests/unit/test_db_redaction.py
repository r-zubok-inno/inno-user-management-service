from types import SimpleNamespace
from typing import cast

from sqlalchemy.engine import ExceptionContext
from sqlalchemy.exc import IntegrityError, StatementError

from src.core.errors import ErrorCode
from src.db.errors import translate_integrity_error
from src.db.redaction import redact_driver_error

_ROW_VALUE = "row-value-marker"


class _DriverError(Exception):
    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message
        self.sqlstate = "23505"
        self.constraint_name = "uq_users_email"
        self.detail: str | None = f"Key (email)=({_ROW_VALUE}) already exists."


def test__redact_driver_error__keeps_identifiers_and_drops_row_values() -> None:
    cause = _DriverError(f"duplicate key {_ROW_VALUE}")
    cause.__context__ = ValueError(_ROW_VALUE)
    original = Exception(f"adapter: {_ROW_VALUE}")
    original.__cause__ = cause
    wrapped = IntegrityError("INSERT", {}, original)

    redact_driver_error(_context(original, wrapped))

    assert cause.detail is None
    assert cause.__context__ is None
    assert _ROW_VALUE not in f"{wrapped} {original} {cause}"
    translated = translate_integrity_error(wrapped)
    assert translated is not None
    assert translated.code is ErrorCode.EMAIL_TAKEN


def test__redact_driver_error__redacts_the_message_attribute() -> None:
    cause = _DriverError(f"duplicate key {_ROW_VALUE}")
    original = Exception(f"adapter: {_ROW_VALUE}")
    original.__cause__ = cause
    wrapped = IntegrityError("INSERT", {}, original)

    redact_driver_error(_context(original, wrapped))

    assert cause.message == (
        '_DriverError: driver message redacted, sqlstate "23505", constraint "uq_users_email"'
    )


def test__redact_driver_error__leaves_non_driver_errors_unchanged() -> None:
    original = ValueError("application failure")
    wrapped = StatementError("failed", "SELECT 1", {}, original)

    redact_driver_error(_context(original, wrapped))

    assert str(original) == "application failure"


def _context(original: BaseException, wrapped: StatementError) -> ExceptionContext:
    context = SimpleNamespace(original_exception=original, sqlalchemy_exception=wrapped)
    return cast(ExceptionContext, context)
