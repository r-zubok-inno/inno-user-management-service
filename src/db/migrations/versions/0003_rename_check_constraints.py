"""rename 0001 check constraints that the naming convention double-prefixed

Revision ID: 0003
Revises: 0002
"""

from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

# (table, name created by 0001 after the "ck_<table>_" convention was applied, intended name)
_RENAMES = (
    ("users", "ck_users_ck_users_role", "ck_users_role"),
    ("users", "ck_users_ck_users_status", "ck_users_status"),
    (
        "one_time_tokens",
        "ck_one_time_tokens_ck_one_time_tokens_purpose",
        "ck_one_time_tokens_purpose",
    ),
)


def upgrade() -> None:
    for table, old, new in _RENAMES:
        op.execute(f"ALTER TABLE {table} RENAME CONSTRAINT {old} TO {new}")


def downgrade() -> None:
    for table, old, new in _RENAMES:
        op.execute(f"ALTER TABLE {table} RENAME CONSTRAINT {new} TO {old}")
