"""purchase approvals, idempotency keys, trainer branding columns

Revision ID: 0005
Revises: 0004
"""

from datetime import datetime
from os import environ
from re import fullmatch

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

_STATUSES = "'pending','approved','denied','expired'"
_HEX_COLOUR = "~ '^#[0-9A-Fa-f]{6}$'"
_BRANDING_COLUMNS = (
    ("primary_colour", sa.CHAR(7)),
    ("secondary_colour", sa.CHAR(7)),
    ("address", sa.String(255)),
    ("website", sa.String(255)),
    ("description", sa.Text()),
)
_COLOUR_CHECKS = ("primary_colour", "secondary_colour")

revision = "0005"
down_revision = "0004"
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
    for name, column_type in _BRANDING_COLUMNS:
        op.add_column("trainer_profiles", sa.Column(name, column_type, nullable=True))
    for name in _COLOUR_CHECKS:
        op.create_check_constraint(
            op.f(f"ck_trainer_profiles_{name}"), "trainer_profiles", f"{name} {_HEX_COLOUR}"
        )

    op.create_table(
        "purchase_approvals",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("player_profile_id", sa.Uuid(), nullable=False),
        sa.Column("parent_user_id", sa.Uuid(), nullable=False),
        sa.Column("trainer_id", sa.Uuid(), nullable=False),
        sa.Column("subject_type", sa.String(32), nullable=False),
        sa.Column("subject_id", sa.Uuid(), nullable=False),
        sa.Column("amount_cents", sa.Integer(), nullable=True),
        sa.Column("token_amount", sa.Integer(), nullable=True),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("requested_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("responded_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("parent_note", sa.String(500), nullable=True),  # scrubbed on erasure
        *_timestamps(),
        sa.PrimaryKeyConstraint("id", name="pk_purchase_approvals"),
        sa.CheckConstraint(
            "(amount_cents IS NULL) <> (token_amount IS NULL) "
            "AND coalesce(amount_cents, token_amount) > 0",
            name=op.f("ck_purchase_approvals_amount"),
        ),
        sa.CheckConstraint(f"status IN ({_STATUSES})", name=op.f("ck_purchase_approvals_status")),
        sa.ForeignKeyConstraint(
            ["player_profile_id"],
            ["player_profiles.id"],
            name="fk_purchase_approvals_player_profile_id_player_profiles",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["parent_user_id"],
            ["users.id"],
            name="fk_purchase_approvals_parent_user_id_users",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["trainer_id"],
            ["trainer_profiles.user_id"],
            name="fk_purchase_approvals_trainer_id_trainer_profiles",
            ondelete="RESTRICT",
        ),
    )
    op.create_index(
        "ix_purchase_approvals_parent_status_expires",
        "purchase_approvals",
        ["parent_user_id", "status", "expires_at"],
    )
    op.create_index(
        "ix_purchase_approvals_pending",
        "purchase_approvals",
        ["expires_at"],
        postgresql_where=sa.text("status = 'pending'"),
    )
    op.create_index(
        "uq_purchase_approvals_open_subject",
        "purchase_approvals",
        ["player_profile_id", "subject_type", "subject_id"],
        unique=True,
        postgresql_where=sa.text("status = 'pending'"),
    )

    op.create_table(
        "idempotency_keys",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("principal_id", sa.Uuid(), nullable=False),
        sa.Column("key", sa.String(200), nullable=False),
        sa.Column("endpoint", sa.String(200), nullable=False),
        sa.Column("request_hash", sa.String(64), nullable=False),
        sa.Column("response_status", sa.Integer(), nullable=True),
        sa.Column("response_body", JSONB(), nullable=True),
        *_timestamps(),
        sa.PrimaryKeyConstraint("id", name="pk_idempotency_keys"),
        sa.UniqueConstraint("principal_id", "key", name="uq_idempotency_keys_principal_key"),
        sa.ForeignKeyConstraint(
            ["principal_id"],
            ["users.id"],
            name="fk_idempotency_keys_principal_id_users",
            ondelete="RESTRICT",
        ),
    )
    op.create_index("ix_idempotency_keys_created_at", "idempotency_keys", ["created_at"])
    _grant_app_role()


def downgrade() -> None:
    op.drop_table("idempotency_keys")
    op.drop_table("purchase_approvals")
    for name in _COLOUR_CHECKS:
        op.drop_constraint(op.f(f"ck_trainer_profiles_{name}"), "trainer_profiles", type_="check")
    for name, _ in _BRANDING_COLUMNS:
        op.drop_column("trainer_profiles", name)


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
