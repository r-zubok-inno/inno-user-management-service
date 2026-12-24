"""marker for a purchase approval whose gateway outcome is unknown

Revision ID: 0006
Revises: 0005
"""

import sqlalchemy as sa
from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "purchase_approvals",
        sa.Column("charge_unconfirmed_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("purchase_approvals", "charge_unconfirmed_at")
