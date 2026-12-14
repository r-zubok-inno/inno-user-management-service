from alembic.autogenerate import compare_metadata
from alembic.command import downgrade, upgrade
from alembic.config import Config
from alembic.migration import MigrationContext
from pytest import MonkeyPatch, mark, raises
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

from src.db.base import Base
from src.models import audit, identity  # noqa: F401  (register tables on Base.metadata)
from tests.conftest import APP_ROLE

pytestmark = mark.integration

_EXPECTED_TABLES = {"users", "profiles", "refresh_tokens", "one_time_tokens", "audit_log"}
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
        context = MigrationContext.configure(sync_connection)  # type: ignore[arg-type]
        return list(compare_metadata(context, Base.metadata))

    async with migrated_engine.connect() as connection:
        assert await connection.run_sync(diff) == []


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
