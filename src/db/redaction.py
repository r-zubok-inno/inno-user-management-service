"""Removes row values from database errors before anything can log them.

`hide_parameters` covers only SQLAlchemy's parameter list. The driver's own message, DETAIL and
chained causes can quote row values too, and the server and the job worker log exceptions without
passing through structlog, so the exceptions themselves are rewritten at the engine.
"""

from sqlalchemy.engine import ExceptionContext
from sqlalchemy.exc import DBAPIError

# Schema identifiers are safe to keep. translate_integrity_error reads constraint_name.
_IDENTIFIER_ATTRIBUTES = ("sqlstate", "table_name", "column_name", "constraint_name")
# Driver attributes that can quote row values.
_FREE_TEXT_ATTRIBUTES = ("detail", "hint", "context", "query", "internal_query")


def redact_driver_error(context: ExceptionContext) -> None:
    """`handle_error` listener: rewrites the raised exceptions in place."""
    wrapped = context.sqlalchemy_exception
    if not isinstance(wrapped, DBAPIError):
        return
    driver_error = context.original_exception
    cause = driver_error.__cause__
    source = cause if cause is not None else driver_error
    message = _safe_message(source)

    for error in (driver_error, cause):
        if error is not None:
            _overwrite_text(error, message)
    if cause is not None:
        # Deeper causes come from argument encoding and quote the rejected value.
        cause.__cause__ = None
        cause.__context__ = None
    error_class = type(driver_error)
    wrapped.args = (f"({error_class.__module__}.{error_class.__name__}) {message}",)


def _safe_message(error: BaseException) -> str:
    parts = [f"{type(error).__name__}: driver message redacted"]
    for attribute in _IDENTIFIER_ATTRIBUTES:
        if identifier := getattr(error, attribute, None):
            label = attribute.removesuffix("_name")
            parts.append(f'{label} "{identifier}"')
    return ", ".join(parts)


def _overwrite_text(error: BaseException, message: str) -> None:
    error.args = (message,)
    for attribute in _FREE_TEXT_ATTRIBUTES:
        if getattr(error, attribute, None) is not None:
            setattr(error, attribute, None)
    if getattr(error, "message", None) is not None:
        vars(error).update(message=message)
