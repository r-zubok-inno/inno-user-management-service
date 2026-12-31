from datetime import UTC, datetime, time, timedelta
from uuid import UUID, uuid4, uuid7

from alembic.autogenerate import compare_metadata
from alembic.command import downgrade, upgrade
from alembic.config import Config
from alembic.migration import MigrationContext
from pytest import MonkeyPatch, mark, raises
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession

from src.core.security import PasswordHasher
from src.db.base import Base
from src.models import (  # noqa: F401  (register tables on Base.metadata)
    approvals,
    audit,
    commerce,
    identity,
    profiles,
)
from src.models.approvals import PurchaseApproval
from src.models.enums import ApprovalStatus
from tests.conftest import APP_ROLE
from tests.fakes.clock import FrozenClock
from tests.helpers import create_player_profile, create_trainer, create_user

pytestmark = mark.integration

_EXPECTED_TABLES = {
    "users",
    "user_email_history",
    "profiles",
    "refresh_tokens",
    "one_time_tokens",
    "audit_log",
    "trainer_profiles",
    "coach_profiles",
    "player_profiles",
    "trainer_player_links",
    "share_links",
    "share_link_events",
    "availability_windows",
    "impersonation_sessions",
    "user_erasures",
    "user_status_changes",
    "purchase_approvals",
    "idempotency_keys",
    "events",
    "rsvps",
    "payment_methods",
    "content_items",
}
_INSERT_USER = text(
    "INSERT INTO users (id, email, password_hash, role, status) "
    "VALUES (gen_random_uuid(), :email, 'x', 'player', 'active')"
)


async def test__migration__creates_expected_tables(migrated_engine: AsyncEngine) -> None:
    async with migrated_engine.connect() as connection:
        rows = await connection.execute(
            text("SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'")
        )
        assert {row[0] for row in rows} >= _EXPECTED_TABLES


async def test__migration__matches_orm_metadata(migrated_engine: AsyncEngine) -> None:
    def diff(sync_connection: object) -> list[object]:
        context = MigrationContext.configure(
            sync_connection,  # type: ignore[arg-type]
            opts={"include_object": _ignore_trigram_indexes},
        )
        return list(compare_metadata(context, Base.metadata))

    async with migrated_engine.connect() as connection:
        assert await connection.run_sync(diff) == []


async def test__migration__check_constraints_follow_the_naming_convention(
    migrated_engine: AsyncEngine,
) -> None:
    async with migrated_engine.connect() as connection:
        rows = await connection.execute(
            text(
                "SELECT conname FROM pg_constraint "
                "WHERE contype = 'c' AND conrelid IN "
                "('users'::regclass, 'one_time_tokens'::regclass)"
            )
        )
        assert {row[0] for row in rows} == {
            "ck_users_role",
            "ck_users_status",
            "ck_one_time_tokens_purpose",
        }


async def test__users__email_is_unique_case_insensitively(migrated_engine: AsyncEngine) -> None:
    async with migrated_engine.connect() as connection:
        transaction = await connection.begin()
        await connection.execute(_INSERT_USER, {"email": "Player@Example.com"})
        with raises(IntegrityError):
            await connection.execute(_INSERT_USER, {"email": "player@example.COM"})
        await transaction.rollback()


async def test__audit_log__app_role_cannot_update_or_delete(migrated_engine: AsyncEngine) -> None:
    async with migrated_engine.connect() as connection:
        transaction = await connection.begin()
        await connection.execute(text(f"SET LOCAL ROLE {APP_ROLE}"))
        await connection.execute(
            text(
                "INSERT INTO audit_log (id, action, target_type) "
                "VALUES (gen_random_uuid(), 'a', 't')"
            )
        )
        with raises(DBAPIError):
            await connection.execute(text("UPDATE audit_log SET action = 'b'"))
        await transaction.rollback()


async def test__audit_log__app_role_cannot_delete(migrated_engine: AsyncEngine) -> None:
    async with migrated_engine.connect() as connection:
        transaction = await connection.begin()
        await connection.execute(text(f"SET LOCAL ROLE {APP_ROLE}"))
        with raises(DBAPIError):
            await connection.execute(text("DELETE FROM audit_log"))
        await transaction.rollback()


async def test__migration__downgrade_then_upgrade_roundtrips(
    migrated_engine: AsyncEngine, monkeypatch: MonkeyPatch
) -> None:
    monkeypatch.setenv("APP_DB_ROLE", APP_ROLE)  # keep the audit_log grants after re-upgrade
    async with migrated_engine.begin() as connection:
        await connection.run_sync(_roundtrip)


def _roundtrip(sync_connection: object) -> None:
    config = Config("alembic.ini")
    config.attributes["connection"] = sync_connection
    downgrade(config, "base")
    upgrade(config, "head")


_EXPIRES = datetime(2027, 1, 1, tzinfo=UTC)
_INSERT_LINK = text(
    "INSERT INTO share_links (id, code, trainer_id, created_by, kind, target_email, "
    "expires_at, max_uses) VALUES (gen_random_uuid(), :code, :uid, :uid, :kind, :email, "
    ":expires, :max_uses)"
)
_INSERT_WINDOW = text(
    "INSERT INTO availability_windows (id, subject_type, subject_id, weekday, start_time, "
    "end_time) VALUES (gen_random_uuid(), :subject_type, :subject_id, :weekday, :start, :end)"
)
_INSERT_COACH = text(
    "INSERT INTO coach_profiles (id, user_id, trainer_id, is_active) "
    "VALUES (gen_random_uuid(), :coach, :trainer, :active)"
)


@mark.parametrize(
    ("kind", "email", "expires", "max_uses", "valid"),
    [
        ("player_static", None, None, None, True),
        ("player_static", None, None, 5, False),
        ("player_static", None, _EXPIRES, None, False),
        ("player_static", "x@example.com", None, None, False),
        ("coach_unique", "c@example.com", _EXPIRES, 1, True),
        ("coach_unique", None, _EXPIRES, 1, False),
        ("coach_unique", "c@example.com", None, 1, False),
        ("coach_unique", "c@example.com", _EXPIRES, 2, False),
    ],
)
async def test__share_links__check_constraint_enforces_kind_shape(
    migrated_engine: AsyncEngine,
    kind: str,
    email: str | None,
    expires: datetime | None,
    max_uses: int | None,
    valid: bool,
) -> None:
    params: dict[str, object] = {
        "kind": kind,
        "email": email,
        "expires": expires,
        "max_uses": max_uses,
    }
    async with migrated_engine.connect() as connection:
        transaction = await connection.begin()
        params["uid"] = await _insert_trainer(connection, "t@example.com")
        params["code"] = "c" * 22
        if valid:
            await connection.execute(_INSERT_LINK, params)
        else:
            with raises(IntegrityError):
                await connection.execute(_INSERT_LINK, params)
        await transaction.rollback()


async def test__coach_profiles__one_active_row_per_user(migrated_engine: AsyncEngine) -> None:
    async with migrated_engine.connect() as connection:
        transaction = await connection.begin()
        trainer_a = await _insert_trainer(connection, "ta@example.com", slug="ta")
        trainer_b = await _insert_trainer(connection, "tb@example.com", slug="tb")
        coach = await _insert_user(connection, "coach@example.com")
        await connection.execute(
            _INSERT_COACH, {"coach": coach, "trainer": trainer_a, "active": False}
        )
        await connection.execute(
            _INSERT_COACH, {"coach": coach, "trainer": trainer_a, "active": True}
        )
        with raises(IntegrityError):
            await connection.execute(
                _INSERT_COACH, {"coach": coach, "trainer": trainer_b, "active": True}
            )
        await transaction.rollback()


@mark.parametrize(
    ("second", "overlaps"),
    [
        ((10, 0, 12, 0), True),  # identical
        ((11, 59, 13, 0), True),  # one minute of overlap
        ((12, 0, 13, 0), False),  # adjacent: half-open range
        ((8, 0, 10, 0), False),  # adjacent from the left
    ],
)
async def test__availability_windows__gist_exclusion_is_half_open(
    migrated_engine: AsyncEngine, second: tuple[int, int, int, int], overlaps: bool
) -> None:
    subject = "00000000-0000-7000-8000-000000000001"
    base = {"subject_type": "player", "subject_id": UUID(subject), "weekday": 1}
    async with migrated_engine.connect() as connection:
        transaction = await connection.begin()
        await connection.execute(_INSERT_WINDOW, {**base, "start": time(10, 0), "end": time(12, 0)})
        row = {**base, "start": time(second[0], second[1]), "end": time(second[2], second[3])}
        if overlaps:
            with raises(IntegrityError, match="ex_availability_no_overlap"):
                await connection.execute(_INSERT_WINDOW, row)
        else:
            await connection.execute(_INSERT_WINDOW, row)
        await transaction.rollback()


async def test__availability_windows__other_weekday_and_other_subject_may_overlap(
    migrated_engine: AsyncEngine,
) -> None:
    base = {"subject_type": "player", "subject_id": uuid4(), "weekday": 1}
    window = {"start": time(10, 0), "end": time(12, 0)}
    async with migrated_engine.connect() as connection:
        transaction = await connection.begin()
        await connection.execute(_INSERT_WINDOW, {**base, **window})
        await connection.execute(_INSERT_WINDOW, {**base, **window, "weekday": 2})
        await connection.execute(_INSERT_WINDOW, {**base, **window, "subject_id": uuid4()})
        await transaction.rollback()


async def test__availability_windows__start_must_precede_end(migrated_engine: AsyncEngine) -> None:
    row = {
        "subject_type": "coach",
        "subject_id": uuid4(),
        "weekday": 0,
        "start": time(12, 0),
        "end": time(12, 0),
    }
    async with migrated_engine.connect() as connection:
        transaction = await connection.begin()
        with raises(IntegrityError):
            await connection.execute(_INSERT_WINDOW, row)
        await transaction.rollback()


async def test__availability_windows__exclusion_constraint_exists_in_catalog(
    migrated_engine: AsyncEngine,
) -> None:
    # compare_metadata does not reliably diff exclusion constraints, so pin it explicitly.
    async with migrated_engine.connect() as connection:
        row = await connection.execute(
            text(
                "SELECT contype::text FROM pg_constraint "
                "WHERE conname = 'ex_availability_no_overlap' "
                "AND conrelid = 'availability_windows'::regclass"
            )
        )
        assert row.scalar_one() == "x"


_INSERT_PLAYER_PROFILE = text(
    "INSERT INTO player_profiles (id, owner_user_id, display_name, is_dependent) "
    "VALUES (gen_random_uuid(), :owner, 'Alex', :dependent)"
)
_INSERT_TPL = text(
    "INSERT INTO trainer_player_links (id, trainer_id, player_profile_id, source, linked_at, "
    "status) VALUES (gen_random_uuid(), :trainer, :profile, 'parent', now(), 'active')"
)


@mark.parametrize("table", ["coach_profiles", "trainer_player_links", "share_links"])
async def test__tenant_fk__rejects_user_without_trainer_profile(
    migrated_engine: AsyncEngine, table: str
) -> None:
    async with migrated_engine.connect() as connection:
        transaction = await connection.begin()
        not_a_trainer = await _insert_user(connection, "plain@example.com")
        other = await _insert_user(connection, "other@example.com")
        with raises(IntegrityError, match="trainer_id"):
            if table == "coach_profiles":
                await connection.execute(
                    _INSERT_COACH, {"coach": other, "trainer": not_a_trainer, "active": True}
                )
            elif table == "trainer_player_links":
                profile = await _insert_player_profile(connection, other, dependent=False)
                await connection.execute(
                    _INSERT_TPL, {"trainer": not_a_trainer, "profile": profile}
                )
            else:
                await connection.execute(
                    _INSERT_LINK,
                    {
                        "code": "c" * 22,
                        "uid": not_a_trainer,
                        "kind": "player_static",
                        "email": None,
                        "expires": None,
                        "max_uses": None,
                    },
                )
        await transaction.rollback()


async def test__player_profiles__second_own_profile_is_rejected(
    migrated_engine: AsyncEngine,
) -> None:
    async with migrated_engine.connect() as connection:
        transaction = await connection.begin()
        owner = await _insert_user(connection, "owner@example.com")
        await _insert_player_profile(connection, owner, dependent=False)
        with raises(IntegrityError, match="uq_player_own_profile"):
            await _insert_player_profile(connection, owner, dependent=False)
        await transaction.rollback()


async def test__player_profiles__own_profile_coexists_with_many_dependents(
    migrated_engine: AsyncEngine,
) -> None:
    async with migrated_engine.connect() as connection:
        transaction = await connection.begin()
        owner = await _insert_user(connection, "parent@example.com")
        await _insert_player_profile(connection, owner, dependent=False)
        await _insert_player_profile(connection, owner, dependent=True)
        await _insert_player_profile(connection, owner, dependent=True)
        await transaction.rollback()


async def _insert_player_profile(
    connection: AsyncConnection, owner: UUID, *, dependent: bool
) -> UUID:
    result = await connection.execute(
        text(f"{_INSERT_PLAYER_PROFILE.text} RETURNING id"),
        {"owner": owner, "dependent": dependent},
    )
    profile_id: UUID = result.scalar_one()
    return profile_id


async def _insert_trainer(connection: AsyncConnection, email: str, *, slug: str = "acme") -> UUID:
    user_id = await _insert_user(connection, email)
    await connection.execute(
        text(
            "INSERT INTO trainer_profiles (user_id, business_name, slug) "
            "VALUES (:uid, 'Acme', :slug)"
        ),
        {"uid": user_id, "slug": slug},
    )
    return user_id


async def _insert_user(connection: AsyncConnection, email: str) -> UUID:
    result = await connection.execute(
        text(
            "INSERT INTO users (id, email, password_hash, role, status) "
            "VALUES (gen_random_uuid(), :email, 'x', 'player', 'active') RETURNING id"
        ),
        {"email": email},
    )
    user_id: UUID = result.scalar_one()
    return user_id


async def test__migration_0004__adds_trigram_indexes_and_act_column(
    migrated_engine: AsyncEngine,
) -> None:
    async with migrated_engine.connect() as connection:
        indexes = {
            row[0] for row in await connection.execute(text("SELECT indexname FROM pg_indexes"))
        }
        columns = {
            row[0]
            for row in await connection.execute(
                text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = 'refresh_tokens'"
                )
            )
        }

    assert {
        "ix_users_email_trgm",
        "ix_profiles_full_name_trgm",
        "ix_users_created_at_id",
    } <= indexes
    assert "act_user_id" in columns


async def test__migration_0004__reason_columns_are_scrubbable(
    migrated_engine: AsyncEngine,
) -> None:
    """D-10: reasons live in mutable tables and must be NULL-able so erasure can scrub them."""
    async with migrated_engine.connect() as connection:
        rows = await connection.execute(
            text(
                "SELECT table_name, is_nullable FROM information_schema.columns "
                "WHERE column_name = 'reason' "
                "AND table_name IN ('impersonation_sessions', 'user_status_changes')"
            )
        )
        nullable = {table: is_nullable for table, is_nullable in rows}

    assert nullable == {"impersonation_sessions": "YES", "user_status_changes": "YES"}


@mark.parametrize(("amount_cents", "token_amount"), [(None, None), (100, 1), (0, None), (None, 0)])
async def test__purchase_approvals__requires_exactly_one_positive_amount(
    db_session: AsyncSession,
    hasher: PasswordHasher,
    clock: FrozenClock,
    amount_cents: int | None,
    token_amount: int | None,
) -> None:
    trainer = await create_trainer(db_session, hasher)
    parent = await create_user(db_session, hasher, email="parent@example.com")
    child = await create_player_profile(db_session, parent, is_dependent=True)

    with raises(IntegrityError, match="ck_purchase_approvals_amount"):
        async with db_session.begin():
            db_session.add(
                PurchaseApproval(
                    player_profile_id=child.id,
                    parent_user_id=parent.id,
                    trainer_id=trainer.id,
                    subject_type="event",
                    subject_id=uuid7(),
                    amount_cents=amount_cents,
                    token_amount=token_amount,
                    status=ApprovalStatus.PENDING,
                    requested_at=clock.now(),
                    expires_at=clock.now() + timedelta(hours=48),
                )
            )


async def test__trainer_profiles__rejects_malformed_colour(
    db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    trainer = await create_trainer(db_session, hasher)

    with raises(IntegrityError, match="ck_trainer_profiles_primary_colour"):
        async with db_session.begin():
            await db_session.execute(
                text("UPDATE trainer_profiles SET primary_colour = 'red' WHERE user_id = :id"),
                {"id": trainer.id},
            )


def _ignore_trigram_indexes(
    obj: object, name: str | None, type_: str, reflected: bool, compare_to: object
) -> bool:
    """Expression GIN indexes (0004) are not declared on the ORM metadata."""
    return not (type_ == "index" and name is not None and name.endswith("_trgm"))
