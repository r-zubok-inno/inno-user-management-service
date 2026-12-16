"""admin phase: impersonation, erasure ledger, status changes, act_user_id, trigram indexes

Revision ID: 0004
Revises: 0003
"""

from datetime import datetime
from os import environ
from re import fullmatch

import sqlalchemy as sa
from alembic import op

_STATUSES = "'pending','active','inactive','deleted'"  # same literal as 0001

revision = "0004"
down_revision = "0003"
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
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")

    op.add_column("refresh_tokens", sa.Column("act_user_id", sa.Uuid(), nullable=True))
    op.create_foreign_key(
        "fk_refresh_tokens_act_user_id_users",
        "refresh_tokens",
        "users",
        ["act_user_id"],
        ["id"],
        ondelete="RESTRICT",
    )

    op.create_table(
        "impersonation_sessions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("admin_user_id", sa.Uuid(), nullable=False),
        sa.Column("target_user_id", sa.Uuid(), nullable=False),
        sa.Column("family_id", sa.Uuid(), nullable=False),
        sa.Column("reason", sa.String(500), nullable=True),  # scrubbed on erasure (D-10)
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("end_reason", sa.String(16), nullable=True),
        *_timestamps(),
        sa.PrimaryKeyConstraint("id", name="pk_impersonation_sessions"),
        sa.UniqueConstraint("family_id", name="uq_impersonation_sessions_family_id"),
        sa.ForeignKeyConstraint(
            ["admin_user_id"],
            ["users.id"],
            name="fk_impersonation_sessions_admin_user_id_users",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["target_user_id"],
            ["users.id"],
            name="fk_impersonation_sessions_target_user_id_users",
            ondelete="RESTRICT",
        ),
    )
    op.create_index(
        "ix_impersonation_open_expires",
        "impersonation_sessions",
        ["expires_at"],
        postgresql_where=sa.text("ended_at IS NULL"),
    )
    op.create_index(
        "ix_impersonation_sessions_target_user_id", "impersonation_sessions", ["target_user_id"]
    )

    op.create_table(
        "user_erasures",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("original_user_id", sa.Uuid(), nullable=False),
        sa.Column("original_email_hash", sa.String(64), nullable=False),
        sa.Column("erased_by", sa.Uuid(), nullable=False),
        sa.Column("reason", sa.String(500), nullable=True),
        sa.Column("erased_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("legal_retention_until", sa.Date(), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_user_erasures"),
        sa.UniqueConstraint("original_user_id", name="uq_user_erasures_original_user_id"),
    )

    op.create_table(
        "user_status_changes",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("actor_user_id", sa.Uuid(), nullable=False),
        sa.Column("from_status", sa.String(32), nullable=False),
        sa.Column("to_status", sa.String(32), nullable=False),
        sa.Column("reason", sa.String(500), nullable=True),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_user_status_changes"),
        # `users.status` is a String(32) with a CHECK in 0001, not a PG enum: mirror that.
        sa.CheckConstraint(
            f"from_status IN ({_STATUSES})", name="ck_user_status_changes_from_status"
        ),
        sa.CheckConstraint(f"to_status IN ({_STATUSES})", name="ck_user_status_changes_to_status"),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name="fk_user_status_changes_user_id_users",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["actor_user_id"],
            ["users.id"],
            name="fk_user_status_changes_actor_user_id_users",
            ondelete="RESTRICT",
        ),
    )
    op.create_index(
        "ix_user_status_changes_user_id_occurred_at",
        "user_status_changes",
        ["user_id", "occurred_at"],
    )

    op.create_index("ix_users_created_at_id", "users", ["created_at", "id"])
    # Expression indexes: repositories/admin.py must use the identical expressions.
    op.execute("CREATE INDEX ix_users_email_trgm ON users USING gin ((email::text) gin_trgm_ops)")
    op.execute(
        "CREATE INDEX ix_profiles_full_name_trgm ON profiles "
        "USING gin ((first_name || ' ' || last_name) gin_trgm_ops)"
    )
    _grant_app_role()


def downgrade() -> None:
    op.execute("DROP INDEX ix_profiles_full_name_trgm")
    op.execute("DROP INDEX ix_users_email_trgm")
    op.drop_index("ix_users_created_at_id", table_name="users")
    op.drop_table("user_erasures")
    op.drop_table("user_status_changes")
    op.drop_table("impersonation_sessions")
    op.drop_constraint("fk_refresh_tokens_act_user_id_users", "refresh_tokens", type_="foreignkey")
    op.drop_column("refresh_tokens", "act_user_id")
    # pg_trgm stays: other objects may rely on it.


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
