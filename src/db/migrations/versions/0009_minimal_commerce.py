"""minimal commerce: events, rsvps, payment methods

Revision ID: 0009
Revises: 0008
"""

from datetime import datetime
from os import environ
from re import fullmatch

import sqlalchemy as sa
from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def _timestamps() -> list[sa.Column[datetime]]:
    return [
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    ]


def upgrade() -> None:
    op.create_table(
        "events",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("trainer_id", sa.Uuid(), nullable=False),
        sa.Column("title", sa.String(120), nullable=False),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ends_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("timezone", sa.String(64), nullable=False),
        sa.Column("price_cents", sa.Integer(), nullable=True),
        sa.Column("token_price", sa.Integer(), nullable=True),
        *_timestamps(),
        sa.PrimaryKeyConstraint("id", name="pk_events"),
        sa.CheckConstraint("starts_at < ends_at", name=op.f("ck_events_span")),
        sa.CheckConstraint(
            "(price_cents IS NULL) <> (token_price IS NULL) "
            "AND coalesce(price_cents, token_price) > 0",
            name=op.f("ck_events_price"),
        ),
        sa.ForeignKeyConstraint(
            ["trainer_id"],
            ["trainer_profiles.user_id"],
            name="fk_events_trainer_id_trainer_profiles",
            ondelete="RESTRICT",
        ),
    )
    op.create_index("ix_events_trainer_starts", "events", ["trainer_id", "starts_at", "id"])

    # No foreign keys: see `Rsvp`.
    op.create_table(
        "rsvps",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("approval_id", sa.Uuid(), nullable=False),
        sa.Column("player_profile_id", sa.Uuid(), nullable=True),
        sa.Column("trainer_id", sa.Uuid(), nullable=True),
        sa.Column("event_id", sa.Uuid(), nullable=True),
        sa.Column("amount_cents", sa.Integer(), nullable=True),
        sa.Column("token_amount", sa.Integer(), nullable=True),
        sa.Column("status", sa.String(32), nullable=False),
        *_timestamps(),
        sa.PrimaryKeyConstraint("id", name="pk_rsvps"),
        sa.UniqueConstraint("approval_id", name="uq_rsvps_approval_id"),
        sa.CheckConstraint("status IN ('confirmed','cancelled')", name=op.f("ck_rsvps_status")),
    )
    op.create_index(
        "uq_rsvps_confirmed_player_event",
        "rsvps",
        ["player_profile_id", "event_id"],
        unique=True,
        postgresql_where=sa.text("status = 'confirmed'"),
    )

    op.create_table(
        "payment_methods",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("provider_token", sa.String(80), nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default=sa.true(), nullable=False),
        *_timestamps(),
        sa.PrimaryKeyConstraint("id", name="pk_payment_methods"),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name="fk_payment_methods_user_id_users",
            ondelete="RESTRICT",
        ),
    )
    op.create_index(
        "uq_payment_methods_active_token",
        "payment_methods",
        ["user_id", "provider_token"],
        unique=True,
        postgresql_where=sa.text("is_active"),
    )
    _grant_app_role()


def downgrade() -> None:
    op.drop_table("payment_methods")
    op.drop_table("rsvps")
    op.drop_table("events")


def _grant_app_role() -> None:
    """New tables are plain DML tables. audit_log keeps its 0001 restrictions."""
    role = environ.get("APP_DB_ROLE")
    if not role:
        return
    if fullmatch(r"[a-z_][a-z0-9_]{0,62}", role) is None:
        raise ValueError("APP_DB_ROLE must be a lower-case SQL identifier")
    quoted = op.get_bind().dialect.identifier_preparer.quote(role)
    op.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {quoted}")
    op.execute(f"REVOKE UPDATE, DELETE, TRUNCATE ON audit_log FROM {quoted}")
