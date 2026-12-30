"""allow trainer_player_links.source = 'admin'

Revision ID: 0008
Revises: 0007
"""

from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None

_NAME = "ck_trainer_player_links_source"


def upgrade() -> None:
    op.drop_constraint(op.f(_NAME), "trainer_player_links", type_="check")
    op.create_check_constraint(
        op.f(_NAME), "trainer_player_links", "source IN ('share_link','parent','admin')"
    )


def downgrade() -> None:
    op.execute("UPDATE trainer_player_links SET source = 'parent' WHERE source = 'admin'")
    op.drop_constraint(op.f(_NAME), "trainer_player_links", type_="check")
    op.create_check_constraint(
        op.f(_NAME), "trainer_player_links", "source IN ('share_link','parent')"
    )
