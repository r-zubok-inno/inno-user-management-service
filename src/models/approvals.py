from datetime import datetime
from uuid import UUID, uuid7

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from src.db.base import Base
from src.models.columns import TimestampMixin, enum_column
from src.models.enums import ApprovalStatus


class PurchaseApproval(TimestampMixin, Base):
    """A child's purchase waiting for the parent (FR-035, BR-009)."""

    __tablename__ = "purchase_approvals"
    __table_args__ = (
        CheckConstraint(
            "(amount_cents IS NULL) <> (token_amount IS NULL) "
            "AND coalesce(amount_cents, token_amount) > 0",
            name="amount",
        ),
        Index(
            "ix_purchase_approvals_parent_status_expires",
            "parent_user_id",
            "status",
            "expires_at",
        ),
        Index(
            "ix_purchase_approvals_pending",
            "expires_at",
            postgresql_where=text("status = 'pending'"),
        ),
        # One open request per child and subject (P4-D1).
        Index(
            "uq_purchase_approvals_open_subject",
            "player_profile_id",
            "subject_type",
            "subject_id",
            unique=True,
            postgresql_where=text("status = 'pending'"),
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid7)
    player_profile_id: Mapped[UUID] = mapped_column(
        ForeignKey("player_profiles.id", ondelete="RESTRICT")
    )
    parent_user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    trainer_id: Mapped[UUID] = mapped_column(
        ForeignKey("trainer_profiles.user_id", ondelete="RESTRICT")
    )
    subject_type: Mapped[str] = mapped_column(String(32))
    subject_id: Mapped[UUID]
    amount_cents: Mapped[int | None] = mapped_column(Integer)  # USD only
    token_amount: Mapped[int | None] = mapped_column(Integer)
    status: Mapped[ApprovalStatus] = mapped_column(enum_column(ApprovalStatus, "status"))
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    responded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    parent_note: Mapped[str | None] = mapped_column(String(500))  # scrubbed on erasure
    # Set while the charge outcome is unknown: the row must not be denied or expired.
    charge_unconfirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class IdempotencyKey(TimestampMixin, Base):
    __tablename__ = "idempotency_keys"
    __table_args__ = (
        UniqueConstraint("principal_id", "key", name="uq_idempotency_keys_principal_key"),
        Index("ix_idempotency_keys_created_at", "created_at"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid7)
    principal_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    key: Mapped[str] = mapped_column(String(200))
    endpoint: Mapped[str] = mapped_column(String(200))
    request_hash: Mapped[str] = mapped_column(String(64))
    # NULL only inside the reserving transaction.
    response_status: Mapped[int | None] = mapped_column(Integer)
    response_body: Mapped[dict[str, str | int | None] | None] = mapped_column(JSONB)
