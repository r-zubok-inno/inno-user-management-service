"""object purge tracking and indexes used by the expired token purge

Revision ID: 0007
Revises: 0006
"""

from alembic import op
from sqlalchemy import Column, DateTime, text

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "user_erasures", Column("objects_purged_at", DateTime(timezone=True), nullable=True)
    )
    op.add_column(
        "user_erasures",
        Column("last_purge_attempt_at", DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_refresh_tokens_successor_id", "refresh_tokens", ["successor_id"])
    op.create_index("ix_refresh_tokens_expires_at", "refresh_tokens", ["expires_at"])
    op.create_index(
        "ix_refresh_tokens_stale_grace",
        "refresh_tokens",
        ["consumed_at"],
        postgresql_where=text("grace_ciphertext IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_refresh_tokens_stale_grace", table_name="refresh_tokens")
    op.drop_index("ix_refresh_tokens_expires_at", table_name="refresh_tokens")
    op.drop_index("ix_refresh_tokens_successor_id", table_name="refresh_tokens")
    op.drop_column("user_erasures", "last_purge_attempt_at")
    op.drop_column("user_erasures", "objects_purged_at")
