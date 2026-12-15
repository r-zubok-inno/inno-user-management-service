from datetime import UTC, datetime
from uuid import uuid4

from pytest import mark, raises

from src.core.errors import DomainError, ErrorCode
from src.core.pagination import Cursor, build_page, decode_cursor, encode_cursor

_AT = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)


def test__cursor__roundtrips() -> None:
    cursor = Cursor(_AT, uuid4())

    assert decode_cursor(encode_cursor(cursor)) == cursor


@mark.parametrize("raw", ["", "not-base64!!", "e30", "bm90LWpzb24"])
def test__cursor__garbage_is_a_validation_error(raw: str) -> None:
    with raises(DomainError) as raised:
        decode_cursor(raw)

    assert raised.value.code is ErrorCode.VALIDATION_ERROR


def test__cursor__naive_timestamp_is_a_validation_error() -> None:
    naive = Cursor(datetime(2026, 12, 14, 12, 0), uuid4())

    with raises(DomainError) as raised:
        decode_cursor(encode_cursor(naive))

    assert raised.value.code is ErrorCode.VALIDATION_ERROR


def test__build_page__extra_row_means_there_is_a_next_cursor() -> None:
    rows = [Cursor(_AT, uuid4()) for _ in range(3)]

    items, next_cursor = build_page(rows, 2, key=lambda row: row)

    assert items == rows[:2]
    assert next_cursor is not None
    assert decode_cursor(next_cursor) == rows[1]


def test__build_page__exact_fit_has_no_next_cursor() -> None:
    rows = [Cursor(_AT, uuid4()) for _ in range(2)]

    assert build_page(rows, 2, key=lambda row: row) == (rows, None)
