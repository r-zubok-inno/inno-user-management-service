from collections.abc import AsyncIterator, Iterator, Mapping
from contextlib import redirect_stderr
from copy import deepcopy
from dataclasses import dataclass
from http import HTTPMethod
from io import StringIO
from logging import getLogger
from logging.config import dictConfig

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pytest import MonkeyPatch, fixture, mark, param, raises
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine
from structlog import PrintLoggerFactory, configure, get_config, get_logger
from uvicorn.config import LOGGING_CONFIG

from src.api import errors
from src.core.logging import configure_logging
from src.db.session import create_engine

pytestmark = mark.integration

_ROW_VALUE = "row-value-marker"
_PROBE_PATH = "/probe"
_APP_LOG = "app-log"
_SERVER_LOG = "server-log"
_UVICORN_LOGGERS = ("uvicorn", "uvicorn.error", "uvicorn.access")


class _RowValueExposedError(Exception):
    """Raised by the marker check only, so that no other failure counts as the expected one."""


_DRIVER_LEAK = mark.xfail(
    raises=_RowValueExposedError,
    strict=True,
    reason="hide_parameters does not cover the driver's own message (review of 3359a83, Minor)",
)


@dataclass(
    kw_only=True,
    frozen=True,
    slots=True,
)
class CapturedLogs:
    server: StringIO
    app: StringIO


@fixture
async def engine(postgres_url: str) -> AsyncIterator[AsyncEngine]:
    app_engine = create_engine(postgres_url)
    yield app_engine
    await app_engine.dispose()


@fixture
def logs(monkeypatch: MonkeyPatch) -> Iterator[CapturedLogs]:
    """Output of the handlers and formatters that uvicorn and the application configure."""
    saved_config = get_config()
    saved_loggers = [
        (logger, logger.handlers[:], logger.level, logger.propagate)
        for logger in map(getLogger, _UVICORN_LOGGERS)
    ]
    captured = CapturedLogs(server=StringIO(), app=StringIO())
    # Same order as a real start: uvicorn configures logging, then the application lifespan.
    # The handlers bind to sys.stderr when they are created, so the redirect can end here.
    with redirect_stderr(captured.server):
        dictConfig(deepcopy(LOGGING_CONFIG))
        configure_logging()
    configure(logger_factory=PrintLoggerFactory(captured.app), cache_logger_on_first_use=False)
    # A logger cached by an earlier test would ignore the configuration above.
    monkeypatch.setattr(errors, "_logger", get_logger(errors.__name__))
    yield captured
    configure(**saved_config)
    for logger, handlers, level, propagate in saved_loggers:
        logger.handlers, logger.propagate = handlers, propagate
        logger.setLevel(level)


@mark.parametrize("log_path", [_APP_LOG, _SERVER_LOG])
@mark.parametrize(
    ("statement", "expected_sqlstate"),
    [
        param("SELECT CAST(:row_value AS text), 1 / 0", "22012", id="bound-parameters"),
        param(
            "INSERT INTO exposure_probe (name) VALUES (:row_value)",
            "23502",
            id="constraint-detail",
            marks=_DRIVER_LEAK,
        ),
        param(
            "SELECT CAST(:row_value AS integer)",
            "22000",  # raised by asyncpg while encoding the argument
            id="argument-type",
            marks=_DRIVER_LEAK,
        ),
    ],
)
async def test__database_error__log_output_hides_row_values(
    statement: str,
    expected_sqlstate: str,
    log_path: str,
    engine: AsyncEngine,
    logs: CapturedLogs,
) -> None:
    app = _build_failing_app(engine, statement, {"row_value": _ROW_VALUE})
    transport = ASGITransport(app=app)

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # The app logs the error, then Starlette re-raises it to the server.
        with raises(DBAPIError) as caught:
            await client.request(HTTPMethod.GET, _PROBE_PATH)

    assert getattr(caught.value.orig, "sqlstate", None) == expected_sqlstate

    if log_path == _APP_LOG:
        output = logs.app.getvalue()
        assert "request.unhandled_error" in output
    else:
        # Stands in for the uvicorn process, which logs the re-raised exception to this logger.
        getLogger("uvicorn.error").error("Exception in ASGI application", exc_info=caught.value)
        output = logs.server.getvalue()
        assert "Exception in ASGI application" in output

    if _ROW_VALUE in output:
        raise _RowValueExposedError(f"row value found in the {log_path}")


def _build_failing_app(
    engine: AsyncEngine, statement: str, parameters: Mapping[str, str]
) -> FastAPI:
    app = FastAPI()
    errors.register_exception_handlers(app)

    @app.get(_PROBE_PATH)
    async def probe() -> None:
        async with engine.connect() as connection:
            # Temporary table: nothing is committed, so the shared database stays untouched.
            await connection.execute(
                text("CREATE TEMPORARY TABLE exposure_probe (name text, required text NOT NULL)")
            )
            await connection.execute(text(statement), parameters)

    return app
