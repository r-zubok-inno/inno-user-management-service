from collections.abc import Mapping, MutableMapping, Sequence
from logging import basicConfig, getLevelName

from structlog import configure, make_filtering_bound_logger
from structlog.contextvars import merge_contextvars
from structlog.processors import JSONRenderer, StackInfoRenderer, TimeStamper, format_exc_info

_REDACTED = "[REDACTED]"
_SENSITIVE_KEYS = frozenset(
    {
        "email",
        "reason",
        "phone",
        "password",
        "new_password",
        "current_password",
        "token",
        "access_token",
        "refresh_token",
        "authorization",
        "birth_date",
        "first_name",
        "last_name",
    }
)


def configure_logging(level: str = "INFO") -> None:
    basicConfig(level=level, format="%(message)s")
    configure(
        processors=[
            merge_contextvars,
            TimeStamper(fmt="iso", utc=True),
            StackInfoRenderer(),
            format_exc_info,
            redact_pii,
            JSONRenderer(),
        ],
        wrapper_class=make_filtering_bound_logger(getLevelName(level)),
        cache_logger_on_first_use=True,
    )


def redact_pii(
    _logger: object, _method: str, event_dict: MutableMapping[str, object]
) -> MutableMapping[str, object]:
    return {key: _redact_value(key, value) for key, value in event_dict.items()}


def _redact_value(key: str, value: object) -> object:
    if key.lower() in _SENSITIVE_KEYS:
        return _REDACTED
    if isinstance(value, Mapping):
        return {
            str(inner_key): _redact_value(str(inner_key), inner)
            for inner_key, inner in value.items()
        }
    if isinstance(value, Sequence) and not isinstance(value, str | bytes):
        return [_redact_value("", item) for item in value]
    return value
