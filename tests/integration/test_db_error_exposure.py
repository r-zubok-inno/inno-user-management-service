from collections.abc import AsyncIterator, Iterator, Mapping
from http import HTTPMethod
from io import StringIO
from logging import getLogger

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pytest import LogCaptureFixture, MonkeyPatch, fixture, mark, param, raises
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine
from structlog import PrintLoggerFactory, configure, get_config, get_logger

from src.api import errors
from src.core.logging import configure_logging
from src.db.session import create_engine

pytestmark = mark.integration

_ROW_VALUE = "row-value-marker"
_PROBE_PATH = "/probe"
_APP_LOG = "app-log"
_SERVER_LOG = "server-log"


class _RowValueExposedError(Exception):
    """Raised by the marker check only, so that no other failure counts as the expected one."""


_DRIVER_LEAK = mark.xfail(
    raises=_RowValueExposedError,
    strict=True,
    reason="hide_parameters does not cover the driver's own message (review of 3359a83, Minor)",
)


@fixture
async def engine(postgres_url: str) -> AsyncIterator[AsyncEngine]:
    app_engine = create_engine(postgres_url)
    yield app_engine
    await app_engine.dispose()


@fixture
def app_log(monkeypatch: MonkeyPatch) -> Iterator[StringIO]:
    """Output of the production structlog chain, as the exception handlers write it."""
    saved_config = get_config()
    output = StringIO()
    configure_logging()
    configure(logger_factory=PrintLoggerFactory(output), cache_logger_on_first_use=False)
    # A logger cached by an earlier test would ignore the configuration above.
    monkeypatch.setattr(errors, "_logger", get_logger(errors.__name__))
    yield output
    configure(**saved_config)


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
    app_log: StringIO,
    caplog: LogCaptureFixture,
) -> None:
    app = _build_failing_app(engine, statement, {"row_value": _ROW_VALUE})
    transport = ASGITransport(app=app)

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # The app logs the error, then Starlette re-raises it to the server.
        with raises(DBAPIError) as caught:
            await client.request(HTTPMethod.GET, _PROBE_PATH)

    assert getattr(caught.value.orig, "sqlstate", None) == expected_sqlstate

    if log_path == _APP_LOG:
        output = app_log.getvalue()
        assert "request.unhandled_error" in output
    else:
        # Stands in for uvicorn, which logs the re-raised exception through standard logging.
        getLogger("uvicorn.error").error("Exception in ASGI application", exc_info=caught.value)
        output = caplog.text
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
