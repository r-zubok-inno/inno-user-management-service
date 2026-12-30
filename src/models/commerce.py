"""Minimal commerce slice: events, the local RSVP ledger and payment method tokens."""

from datetime import datetime
from uuid import UUID, uuid7

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    text,
    true,
)
from sqlalchemy.orm import Mapped, mapped_column

from src.db.base import Base
from src.models.columns import TimestampMixin, enum_column
from src.models.enums import RsvpStatus


class Event(TimestampMixin, Base):
    """Minimal Epic-02 slice: enough to request a paid RSVP."""

    __tablename__ = "events"
    __table_args__ = (
        CheckConstraint("starts_at < ends_at", name="span"),
        CheckConstraint(
            "(price_cents IS NULL) <> (token_price IS NULL) "
            "AND coalesce(price_cents, token_price) > 0",
            name="price",
        ),
        Index("ix_events_trainer_starts", "trainer_id", "starts_at", "id"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid7)
    trainer_id: Mapped[UUID] = mapped_column(
        ForeignKey("trainer_profiles.user_id", ondelete="RESTRICT")
    )
    title: Mapped[str] = mapped_column(String(120))
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ends_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    timezone: Mapped[str] = mapped_column(String(64))
    price_cents: Mapped[int | None] = mapped_column(Integer)
    token_price: Mapped[int | None] = mapped_column(Integer)


class Rsvp(TimestampMixin, Base):
    """Ledger of the local purchase adapter.

    NO foreign keys on purpose: the adapter writes in its own transaction while the caller holds
    FOR UPDATE on the parent user. An FK check needs KEY SHARE on that row and would wait until
    the gateway timeout.
    """

    __tablename__ = "rsvps"
    __table_args__ = (
        UniqueConstraint("approval_id", name="uq_rsvps_approval_id"),
        Index(
            "uq_rsvps_confirmed_player_event",
            "player_profile_id",
            "event_id",
            unique=True,
            postgresql_where=text("status = 'confirmed'"),
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid7)
    approval_id: Mapped[UUID]  # idempotency key of the gateway call
    player_profile_id: Mapped[UUID | None]  # NULL only on a cancellation tombstone
    trainer_id: Mapped[UUID | None]
    event_id: Mapped[UUID | None]
    amount_cents: Mapped[int | None] = mapped_column(Integer)
    token_amount: Mapped[int | None] = mapped_column(Integer)
    status: Mapped[RsvpStatus] = mapped_column(enum_column(RsvpStatus, "status"))


class PaymentMethod(TimestampMixin, Base):
    """Holds only the provider's opaque token, never card data (PCI DSS)."""

    __tablename__ = "payment_methods"
    __table_args__ = (
        Index(
            "uq_payment_methods_active_token",
            "user_id",
            "provider_token",
            unique=True,
            postgresql_where=text("is_active"),
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid7)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    provider_token: Mapped[str] = mapped_column(String(80))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
