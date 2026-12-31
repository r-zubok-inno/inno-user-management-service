from datetime import datetime
from uuid import UUID, uuid7

from sqlalchemy import DateTime, Index, String, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from src.db.base import Base

# Written by registration, read by erasure to find invited addresses.
SHARE_LINK_REDEEMED_ACTION = "share_link.redeemed"


class AuditLog(Base):
    """Append-only; no foreign keys by design (architect section 3).

    `metadata` holds ids and field names only.
    """

    __tablename__ = "audit_log"
    __table_args__ = (
        Index("ix_audit_log_target", "target_type", "target_id", "occurred_at"),
        Index("ix_audit_log_actor", "actor_user_id", "occurred_at"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid7)
    actor_user_id: Mapped[UUID | None]
    act_user_id: Mapped[UUID | None]
    action: Mapped[str] = mapped_column(String(64))
    target_type: Mapped[str] = mapped_column(String(64))
    target_id: Mapped[UUID | None]
    metadata_: Mapped[dict[str, str | None] | None] = mapped_column("metadata", JSONB)
    request_id: Mapped[str | None] = mapped_column(String(64))
    ip_hash: Mapped[str | None] = mapped_column(String(64))
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
