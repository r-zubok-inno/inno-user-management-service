"""profile graph: trainer/coach/player profiles, links, share links, availability

Revision ID: 0002
Revises: 0001
"""

from datetime import datetime
from os import environ
from re import fullmatch

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

_USER_FK = "users.id"


def _timestamps() -> list[sa.Column[datetime]]:
    return [
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    ]


def _user_fk(table: str, column: str) -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(
        [column], [_USER_FK], name=f"fk_{table}_{column}_users", ondelete="RESTRICT"
    )


def _trainer_fk(table: str) -> sa.ForeignKeyConstraint:
    # Tenant root: only users with a trainer profile may own tenant data.
    return sa.ForeignKeyConstraint(
        ["trainer_id"],
        ["trainer_profiles.user_id"],
        name=f"fk_{table}_trainer_id_trainer_profiles",
        ondelete="RESTRICT",
    )


def _in_check(column: str, values: tuple[str, ...], table: str, name: str) -> sa.CheckConstraint:
    quoted = ",".join(f"'{value}'" for value in values)
    return sa.CheckConstraint(f"{column} IN ({quoted})", name=op.f(f"ck_{table}_{name}"))


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS btree_gist")
    op.execute("CREATE TYPE timerange AS RANGE (subtype = time)")  # G-09

    op.create_table(
        "trainer_profiles",
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("business_name", sa.String(200), nullable=False),
        sa.Column("slug", sa.String(80), nullable=False),
        sa.Column("logo_key", sa.String(255), nullable=True),
        *_timestamps(),
        sa.PrimaryKeyConstraint("user_id", name="pk_trainer_profiles"),
        _user_fk("trainer_profiles", "user_id"),
        sa.UniqueConstraint("slug", name="uq_trainer_profiles_slug"),
    )

    op.create_table(
        "coach_profiles",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("trainer_id", sa.Uuid(), nullable=False),
        sa.Column("bio", sa.Text(), nullable=True),
        sa.Column("credentials", sa.Text(), nullable=True),
        sa.Column(
            "certifications",
            postgresql.JSONB(),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("is_public", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column(
            "joined_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        *_timestamps(),
        sa.PrimaryKeyConstraint("id", name="pk_coach_profiles"),
        _user_fk("coach_profiles", "user_id"),
        _trainer_fk("coach_profiles"),
    )
    op.create_index(
        "uq_coach_one_active_trainer",
        "coach_profiles",
        ["user_id"],
        unique=True,
        postgresql_where=sa.text("is_active"),
    )
    op.create_index(
        "ix_coach_profiles_trainer_active", "coach_profiles", ["trainer_id", "is_active"]
    )

    op.create_table(
        "player_profiles",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("owner_user_id", sa.Uuid(), nullable=False),
        sa.Column("login_user_id", sa.Uuid(), nullable=True),
        sa.Column("display_name", sa.String(100), nullable=False),
        sa.Column("birth_date", sa.Date(), nullable=True),
        sa.Column("gender", sa.String(32), nullable=True),
        sa.Column("skill_level", sa.Text(), nullable=True),
        sa.Column("school", sa.String(255), nullable=True),
        sa.Column("jersey_number", sa.SmallInteger(), nullable=True),
        sa.Column("is_dependent", sa.Boolean(), nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("emergency_contact", postgresql.JSONB(), nullable=True),
        sa.Column(
            "token_spend_requires_approval",
            sa.Boolean(),
            server_default=sa.text("true"),
            nullable=False,
        ),
        *_timestamps(),
        sa.PrimaryKeyConstraint("id", name="pk_player_profiles"),
        _user_fk("player_profiles", "owner_user_id"),
        _user_fk("player_profiles", "login_user_id"),
        sa.UniqueConstraint("login_user_id", name="uq_player_profiles_login_user_id"),
        _in_check("gender", ("male", "female", "other"), "player_profiles", "gender"),
        sa.CheckConstraint(
            "jersey_number IS NULL OR jersey_number BETWEEN 0 AND 99",
            name=op.f("ck_player_profiles_jersey"),
        ),
    )
    op.create_index("ix_player_profiles_owner", "player_profiles", ["owner_user_id"])
    op.create_index(
        "uq_player_own_profile",
        "player_profiles",
        ["owner_user_id"],
        unique=True,
        postgresql_where=sa.text("NOT is_dependent"),
    )

    op.create_table(
        "share_links",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("code", sa.String(32), nullable=False),
        sa.Column("trainer_id", sa.Uuid(), nullable=False),
        sa.Column("created_by", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("target_email", postgresql.CITEXT(), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("max_uses", sa.Integer(), nullable=True),
        sa.Column("use_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        *_timestamps(),
        sa.PrimaryKeyConstraint("id", name="pk_share_links"),
        _trainer_fk("share_links"),
        _user_fk("share_links", "created_by"),
        sa.UniqueConstraint("code", name="uq_share_links_code"),
        _in_check("kind", ("player_static", "coach_unique"), "share_links", "kind"),
        sa.CheckConstraint(
            "(kind = 'player_static' AND expires_at IS NULL AND max_uses IS NULL "
            "AND target_email IS NULL) OR "
            "(kind = 'coach_unique' AND expires_at IS NOT NULL AND max_uses = 1 "
            "AND target_email IS NOT NULL)",
            name=op.f("ck_share_links_kind_shape"),
        ),
        sa.CheckConstraint(
            "use_count >= 0 AND (max_uses IS NULL OR use_count <= max_uses)",
            name=op.f("ck_share_links_use_count"),
        ),
    )
    op.create_index("ix_share_links_trainer", "share_links", ["trainer_id", "created_at"])

    op.create_table(
        "trainer_player_links",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("trainer_id", sa.Uuid(), nullable=False),
        sa.Column("player_profile_id", sa.Uuid(), nullable=False),
        sa.Column("source", sa.String(32), nullable=False),
        sa.Column("share_link_id", sa.Uuid(), nullable=True),
        sa.Column("linked_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        *_timestamps(),
        sa.PrimaryKeyConstraint("id", name="pk_trainer_player_links"),
        _trainer_fk("trainer_player_links"),
        sa.ForeignKeyConstraint(
            ["player_profile_id"],
            ["player_profiles.id"],
            name="fk_trainer_player_links_player_profile_id_player_profiles",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["share_link_id"],
            ["share_links.id"],
            name="fk_trainer_player_links_share_link_id_share_links",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint("trainer_id", "player_profile_id", name="uq_tpl_trainer_player"),
        _in_check("source", ("share_link", "parent"), "trainer_player_links", "source"),
        _in_check("status", ("active", "inactive"), "trainer_player_links", "status"),
    )
    op.create_index("ix_tpl_trainer_status", "trainer_player_links", ["trainer_id", "status"])
    op.create_index("ix_tpl_player_status", "trainer_player_links", ["player_profile_id", "status"])

    op.create_table(
        "share_link_events",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("share_link_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ua_hash", sa.String(64), nullable=True),
        sa.Column("ip_hash", sa.String(64), nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_share_link_events"),
        sa.ForeignKeyConstraint(
            ["share_link_id"],
            ["share_links.id"],
            name="fk_share_link_events_share_link_id_share_links",
            ondelete="RESTRICT",
        ),
        _in_check("kind", ("opened", "registered"), "share_link_events", "kind"),
    )
    op.create_index(
        "ix_share_link_events_link", "share_link_events", ["share_link_id", "occurred_at"]
    )

    op.create_table(
        "availability_windows",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("subject_type", sa.String(32), nullable=False),
        sa.Column("subject_id", sa.Uuid(), nullable=False),
        sa.Column("weekday", sa.SmallInteger(), nullable=False),
        sa.Column("start_time", sa.Time(), nullable=False),
        sa.Column("end_time", sa.Time(), nullable=False),
        sa.Column("is_available", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        *_timestamps(),
        sa.PrimaryKeyConstraint("id", name="pk_availability_windows"),
        _in_check("subject_type", ("player", "coach"), "availability_windows", "subject_type"),
        sa.CheckConstraint("weekday BETWEEN 0 AND 6", name=op.f("ck_availability_windows_weekday")),
        sa.CheckConstraint(
            "start_time < end_time", name=op.f("ck_availability_windows_time_order")
        ),
    )
    op.execute(
        "ALTER TABLE availability_windows ADD CONSTRAINT ex_availability_no_overlap "
        "EXCLUDE USING gist (subject_type WITH =, subject_id WITH =, weekday WITH =, "
        "timerange(start_time, end_time, '[)') WITH &&)"
    )
    op.create_index(
        "ix_availability_subject", "availability_windows", ["subject_type", "subject_id"]
    )

    _grant_app_role()


def downgrade() -> None:
    for table in (
        "availability_windows",
        "share_link_events",
        "trainer_player_links",
        "share_links",
        "player_profiles",
        "coach_profiles",
        "trainer_profiles",
    ):
        op.drop_table(table)
    op.execute("DROP TYPE timerange")  # btree_gist stays: other objects may rely on it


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
