from datetime import datetime
from uuid import UUID

from sqlalchemy import ColumnElement, true, tuple_
from sqlalchemy.orm import InstrumentedAttribute

from src.core.pagination import Cursor


def keyset_after(
    created_at: InstrumentedAttribute[datetime],
    row_id: InstrumentedAttribute[UUID],
    cursor: Cursor | None,
) -> ColumnElement[bool]:
    """Ascending keyset condition on (created_at, id)."""
    if cursor is None:
        return true()
    return tuple_(created_at, row_id) > tuple_(cursor.created_at, cursor.id)
