from asyncio import run

from alembic import context
from sqlalchemy import Connection
from sqlalchemy.ext.asyncio import create_async_engine

from src.core.config import get_settings
from src.db.base import Base
from src.models import approvals, audit, commerce, content, identity, profiles  # noqa: F401

target_metadata = Base.metadata


def _run_migrations(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=target_metadata, compare_type=True)
    with context.begin_transaction():
        context.run_migrations()


async def _run_async() -> None:
    engine = create_async_engine(get_settings().database_url)
    async with engine.connect() as connection:
        await connection.run_sync(_run_migrations)
    await engine.dispose()


def run_migrations_online() -> None:
    # Tests pass an open sync connection (Alembic async cookbook); the CLI builds its own engine.
    existing = context.config.attributes.get("connection")
    if existing is not None:
        _run_migrations(existing)
    else:
        run(_run_async())


run_migrations_online()
