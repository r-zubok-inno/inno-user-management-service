from datetime import date, datetime, time
from uuid import UUID, uuid7

from sqlalchemy import (
    CHAR,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    SmallInteger,
    String,
    Text,
    Time,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import CITEXT, JSONB, ExcludeConstraint
from sqlalchemy.orm import Mapped, mapped_column

from src.db.base import Base
from src.models.columns import TimestampMixin, enum_column
from src.models.enums import (
    AvailabilitySubject,
    Gender,
    LinkSource,
    LinkStatus,
    ShareLinkEventKind,
    ShareLinkKind,
)


def _user_fk() -> ForeignKey:
    # A ForeignKey instance can belong to one column only, hence a factory.
    return ForeignKey("users.id", ondelete="RESTRICT")


def _trainer_fk() -> ForeignKey:
    return ForeignKey("trainer_profiles.user_id", ondelete="RESTRICT")


class TrainerProfile(TimestampMixin, Base):
    """The tenant root. Created by admin provisioning in P3; tests create it directly."""

    __tablename__ = "trainer_profiles"
    __table_args__ = (
        CheckConstraint(r"primary_colour ~ '^#[0-9A-Fa-f]{6}$'", name="primary_colour"),
        CheckConstraint(r"secondary_colour ~ '^#[0-9A-Fa-f]{6}$'", name="secondary_colour"),
    )

    user_id: Mapped[UUID] = mapped_column(_user_fk(), primary_key=True)
    business_name: Mapped[str] = mapped_column(String(200))
    slug: Mapped[str] = mapped_column(String(80), unique=True)
    logo_key: Mapped[str | None] = mapped_column(String(255))
    primary_colour: Mapped[str | None] = mapped_column(CHAR(7))
    secondary_colour: Mapped[str | None] = mapped_column(CHAR(7))
    address: Mapped[str | None] = mapped_column(String(255))
    website: Mapped[str | None] = mapped_column(String(255))
    description: Mapped[str | None] = mapped_column(Text)


class CoachProfile(TimestampMixin, Base):
    __tablename__ = "coach_profiles"
    __table_args__ = (
        Index(
            "uq_coach_one_active_trainer",
            "user_id",
            unique=True,
            postgresql_where=text("is_active"),
        ),
        Index("ix_coach_profiles_trainer_active", "trainer_id", "is_active"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid7)
    user_id: Mapped[UUID] = mapped_column(_user_fk())
    trainer_id: Mapped[UUID] = mapped_column(_trainer_fk())
    bio: Mapped[str | None] = mapped_column(Text)
    credentials: Mapped[str | None] = mapped_column(Text)
    certifications: Mapped[list[dict[str, str | int | None]]] = mapped_column(
        JSONB, server_default=text("'[]'::jsonb")
    )
    is_public: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    is_active: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    joined_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class PlayerProfile(TimestampMixin, Base):
    __tablename__ = "player_profiles"
    __table_args__ = (
        Index("ix_player_profiles_owner", "owner_user_id"),
        # One own (non-dependent) profile per user: tenant-context lookup must be unambiguous.
        Index(
            "uq_player_own_profile",
            "owner_user_id",
            unique=True,
            postgresql_where=text("NOT is_dependent"),
        ),
        CheckConstraint("jersey_number IS NULL OR jersey_number BETWEEN 0 AND 99", name="jersey"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid7)
    owner_user_id: Mapped[UUID] = mapped_column(_user_fk())
    login_user_id: Mapped[UUID | None] = mapped_column(_user_fk(), unique=True)
    display_name: Mapped[str] = mapped_column(String(100))
    birth_date: Mapped[date | None] = mapped_column(Date)
    gender: Mapped[Gender | None] = mapped_column(enum_column(Gender, "gender"))
    skill_level: Mapped[str | None] = mapped_column(Text)  # free text until Q-01.01
    school: Mapped[str | None] = mapped_column(String(255))
    jersey_number: Mapped[int | None] = mapped_column(SmallInteger)
    is_dependent: Mapped[bool] = mapped_column(Boolean)
    is_active: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    emergency_contact: Mapped[dict[str, str | None] | None] = mapped_column(JSONB)
    token_spend_requires_approval: Mapped[bool] = mapped_column(
        Boolean, server_default=text("true")
    )


class TrainerPlayerLink(TimestampMixin, Base):
    __tablename__ = "trainer_player_links"
    __table_args__ = (
        UniqueConstraint("trainer_id", "player_profile_id", name="uq_tpl_trainer_player"),
        Index("ix_tpl_trainer_status", "trainer_id", "status"),
        Index("ix_tpl_player_status", "player_profile_id", "status"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid7)
    trainer_id: Mapped[UUID] = mapped_column(_trainer_fk())
    player_profile_id: Mapped[UUID] = mapped_column(
        ForeignKey("player_profiles.id", ondelete="RESTRICT")
    )
    source: Mapped[LinkSource] = mapped_column(enum_column(LinkSource, "source"))
    share_link_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("share_links.id", ondelete="RESTRICT")
    )
    linked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    status: Mapped[LinkStatus] = mapped_column(enum_column(LinkStatus, "status"))


class ShareLink(TimestampMixin, Base):
    """BR-013: kind-specific shape is enforced by CHECK constraints, not only by services."""

    __tablename__ = "share_links"
    __table_args__ = (
        CheckConstraint(
            "(kind = 'player_static' AND expires_at IS NULL AND max_uses IS NULL "
            "AND target_email IS NULL) OR "
            "(kind = 'coach_unique' AND expires_at IS NOT NULL AND max_uses = 1 "
            "AND target_email IS NOT NULL)",
            name="kind_shape",
        ),
        CheckConstraint(
            "use_count >= 0 AND (max_uses IS NULL OR use_count <= max_uses)", name="use_count"
        ),
        Index("ix_share_links_trainer", "trainer_id", "created_at"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid7)
    code: Mapped[str] = mapped_column(String(32), unique=True)
    trainer_id: Mapped[UUID] = mapped_column(_trainer_fk())
    created_by: Mapped[UUID] = mapped_column(_user_fk())
    kind: Mapped[ShareLinkKind] = mapped_column(enum_column(ShareLinkKind, "kind"))
    target_email: Mapped[str | None] = mapped_column(CITEXT)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    max_uses: Mapped[int | None] = mapped_column(Integer)
    use_count: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    is_active: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))


class ShareLinkEvent(Base):
    __tablename__ = "share_link_events"
    __table_args__ = (Index("ix_share_link_events_link", "share_link_id", "occurred_at"),)

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid7)
    share_link_id: Mapped[UUID] = mapped_column(ForeignKey("share_links.id", ondelete="RESTRICT"))
    kind: Mapped[ShareLinkEventKind] = mapped_column(enum_column(ShareLinkEventKind, "kind"))
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ua_hash: Mapped[str | None] = mapped_column(String(64))
    ip_hash: Mapped[str | None] = mapped_column(String(64))


class AvailabilityWindow(TimestampMixin, Base):
    """Local wall-clock window; the owner's profile timezone gives it meaning (FR-037)."""

    __tablename__ = "availability_windows"
    __table_args__ = (
        CheckConstraint("weekday BETWEEN 0 AND 6", name="weekday"),
        CheckConstraint("start_time < end_time", name="time_order"),
        # Half-open [start, end): adjacent windows are allowed (G-09).
        ExcludeConstraint(
            ("subject_type", "="),
            ("subject_id", "="),
            ("weekday", "="),
            (text("timerange(start_time, end_time, '[)')"), "&&"),
            using="gist",
            name="ex_availability_no_overlap",
        ),
        Index("ix_availability_subject", "subject_type", "subject_id"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid7)
    subject_type: Mapped[AvailabilitySubject] = mapped_column(
        enum_column(AvailabilitySubject, "subject_type")
    )
    subject_id: Mapped[UUID]
    weekday: Mapped[int] = mapped_column(SmallInteger)
    start_time: Mapped[time] = mapped_column(Time)
    end_time: Mapped[time] = mapped_column(Time)
    is_available: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
