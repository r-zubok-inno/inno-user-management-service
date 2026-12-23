from collections.abc import AsyncIterator, Mapping
from traceback import format_exception

from pytest import fixture, mark, param, raises
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine

from src.db.session import create_engine

pytestmark = mark.integration

_ROW_VALUE = "row-value-marker"
_DRIVER_LEAK = mark.xfail(
    raises=AssertionError,
    strict=True,
    reason="hide_parameters does not cover the driver's own message (review of 3359a83, Minor)",
)


@fixture
async def engine(postgres_url: str) -> AsyncIterator[AsyncEngine]:
    app_engine = create_engine(postgres_url)
    yield app_engine
    await app_engine.dispose()


@mark.parametrize(
    ("statement", "parameters", "expected_error"),
    [
        param(
            "SELECT CAST(:row_value AS text), 1 / 0",
            {"row_value": _ROW_VALUE},
            "division by zero",
            id="bound-parameters",
        ),
        param(
            "INSERT INTO exposure_probe (name) VALUES (:row_value)",
            {"row_value": _ROW_VALUE},
            "violates not-null constraint",
            id="constraint-detail",
            marks=_DRIVER_LEAK,
        ),
        param(
            "SELECT CAST(:row_value AS integer)",
            {"row_value": _ROW_VALUE},
            "invalid input for query argument",
            id="argument-type",
            marks=_DRIVER_LEAK,
        ),
    ],
)
async def test__create_engine__formatted_database_error_hides_row_values(
    statement: str,
    parameters: Mapping[str, str],
    expected_error: str,
    engine: AsyncEngine,
) -> None:
    async with engine.connect() as connection:
        # Temporary table: nothing is committed, so the shared database stays untouched.
        await connection.execute(
            text("CREATE TEMPORARY TABLE exposure_probe (name text, required text NOT NULL)")
        )
        with raises(DBAPIError) as caught:
            await connection.execute(text(statement), parameters)

    formatted = "".join(format_exception(caught.value))
    assert expected_error in formatted
    assert _ROW_VALUE not in formatted
