from datetime import date, datetime
from uuid import UUID, uuid7

from sqlalchemy import Boolean, Date, DateTime, ForeignKey, Index, LargeBinary, String, text
from sqlalchemy.dialects.postgresql import CITEXT, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from src.db.base import Base
from src.models.columns import TimestampMixin, enum_column
from src.models.enums import OneTimeTokenPurpose, Role, UserStatus


class User(TimestampMixin, Base):
    __tablename__ = "users"
    __table_args__ = (
        Index("ix_users_role_status", "role", "status"),
        Index("ix_users_created_at_id", "created_at", "id"),  # keyset order of the admin directory
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid7)
    email: Mapped[str] = mapped_column(CITEXT, unique=True)
    username: Mapped[str | None] = mapped_column(CITEXT, unique=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    role: Mapped[Role] = mapped_column(enum_column(Role, "role"))
    status: Mapped[UserStatus] = mapped_column(enum_column(UserStatus, "status"))
    is_email_verified: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    must_change_password: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Profile(TimestampMixin, Base):
    __tablename__ = "profiles"

    user_id: Mapped[UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), primary_key=True
    )
    first_name: Mapped[str] = mapped_column(String(100))
    last_name: Mapped[str] = mapped_column(String(100))
    phone: Mapped[str | None] = mapped_column(String(32))
    avatar_key: Mapped[str | None] = mapped_column(String(255))
    school: Mapped[str | None] = mapped_column(String(255))
    timezone: Mapped[str] = mapped_column(String(64), server_default=text("'UTC'"))


class RefreshToken(TimestampMixin, Base):
    __tablename__ = "refresh_tokens"
    __table_args__ = (
        Index("ix_refresh_family_open", "family_id", postgresql_where=text("revoked_at IS NULL")),
        Index("ix_refresh_tokens_user_id", "user_id"),
        Index("ix_refresh_tokens_successor_id", "successor_id"),
        Index("ix_refresh_tokens_expires_at", "expires_at"),
        Index(
            "ix_refresh_tokens_stale_grace",
            "consumed_at",
            postgresql_where=text("grace_ciphertext IS NOT NULL"),
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid7)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    family_id: Mapped[UUID]
    trainer_id: Mapped[UUID | None] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    # Set only on impersonation families (TASK-003 D-01); copied to every successor.
    act_user_id: Mapped[UUID | None] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    successor_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("refresh_tokens.id", ondelete="RESTRICT")
    )
    grace_ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary)
    ua_hash: Mapped[str | None] = mapped_column(String(64))
    ip_hash: Mapped[str | None] = mapped_column(String(64))


class OneTimeToken(TimestampMixin, Base):
    __tablename__ = "one_time_tokens"
    __table_args__ = (
        Index(
            "ix_ott_user_purpose_open",
            "user_id",
            "purpose",
            postgresql_where=text("used_at IS NULL"),
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid7)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    purpose: Mapped[OneTimeTokenPurpose] = mapped_column(
        enum_column(OneTimeTokenPurpose, "purpose")
    )
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    payload: Mapped[dict[str, str] | None] = mapped_column(JSONB)
    # AES-GCM blob of the raw token, kept only until the email is sent or the token is spent (A2).
    delivery_ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ImpersonationSession(TimestampMixin, Base):
    __tablename__ = "impersonation_sessions"
    __table_args__ = (
        Index(
            "ix_impersonation_open_expires",
            "expires_at",
            postgresql_where=text("ended_at IS NULL"),
        ),
        Index("ix_impersonation_sessions_target_user_id", "target_user_id"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid7)
    admin_user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    target_user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    family_id: Mapped[UUID] = mapped_column(unique=True)  # refresh family; the `fid` claim
    # NULL-able: scrubbed when the target is erased (TASK-003 D-10); the API requires min_length=5.
    reason: Mapped[str | None] = mapped_column(String(500))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    end_reason: Mapped[str | None] = mapped_column(
        String(16)
    )  # exit | expired | deactivated | erased


class UserStatusChange(Base):
    """Status history of admin deactivate/reactivate. Holds the free-text reason (D-10).

    The reason is kept here, not in the append-only `audit_log`, so erasure can scrub it.
    """

    __tablename__ = "user_status_changes"
    __table_args__ = (
        Index("ix_user_status_changes_user_id_occurred_at", "user_id", "occurred_at"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid7)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    actor_user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    from_status: Mapped[UserStatus] = mapped_column(enum_column(UserStatus, "from_status"))
    to_status: Mapped[UserStatus] = mapped_column(enum_column(UserStatus, "to_status"))
    reason: Mapped[str | None] = mapped_column(String(500))
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class UserEmailHistory(Base):
    """Addresses a user replaced. Exists so erasure can find them (01.13#7); deleted by it."""

    __tablename__ = "user_email_history"
    __table_args__ = (Index("ix_user_email_history_user_id", "user_id"),)

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid7)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    email: Mapped[str] = mapped_column(CITEXT)
    replaced_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class UserErasure(Base):
    """Retention ledger (BR-011). `original_user_id` has no FK on purpose."""

    __tablename__ = "user_erasures"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid7)
    original_user_id: Mapped[UUID] = mapped_column(unique=True)
    original_email_hash: Mapped[str] = mapped_column(String(64))
    erased_by: Mapped[UUID]
    reason: Mapped[str | None] = mapped_column(String(500))
    erased_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    legal_retention_until: Mapped[date] = mapped_column(Date)
    # NULL until the sweep has deleted every stored object of the erased user.
    objects_purged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Orders the sweep, so rows that keep failing cannot hold back the others.
    last_purge_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
