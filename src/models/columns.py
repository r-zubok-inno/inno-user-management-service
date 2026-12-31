from datetime import datetime
from enum import StrEnum

from sqlalchemy import DateTime, Enum, func
from sqlalchemy.orm import Mapped, mapped_column


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


def enum_column(enum_cls: type[StrEnum], name: str, *, length: int = 32) -> Enum:
    """VARCHAR + named CHECK instead of a native PG enum (cheap to extend in a migration)."""
    return Enum(
        enum_cls,
        name=name,
        native_enum=False,
        length=length,
        values_callable=_values,
        create_constraint=True,
    )


def _values(enum_cls: type[StrEnum]) -> list[str]:
    return [member.value for member in enum_cls]
