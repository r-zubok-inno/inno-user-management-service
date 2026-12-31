"""replaced email addresses, so erasure can find them

Revision ID: 0011
Revises: 0010
"""

from os import environ
from re import fullmatch

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "user_email_history",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("email", postgresql.CITEXT(), nullable=False),
        sa.Column("replaced_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_user_email_history"),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name="fk_user_email_history_user_id_users",
            ondelete="RESTRICT",
        ),
    )
    op.create_index("ix_user_email_history_user_id", "user_email_history", ["user_id"])
    _grant_app_role()


def downgrade() -> None:
    op.drop_table("user_email_history")


def _grant_app_role() -> None:
    """Rows are written once and deleted by erasure, never updated."""
    role = environ.get("APP_DB_ROLE")
    if not role:
        return
    if fullmatch(r"[a-z_][a-z0-9_]{0,62}", role) is None:
        raise ValueError("APP_DB_ROLE must be a lower-case SQL identifier")
    quoted = op.get_bind().dialect.identifier_preparer.quote(role)
    op.execute(f"GRANT SELECT, INSERT, DELETE ON user_email_history TO {quoted}")
