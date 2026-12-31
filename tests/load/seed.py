"""Seeds a disposable database for k6. Run: `uv run python -m tests.load.seed`."""

from asyncio import run
from os import environ
from uuid import UUID, uuid7

from sqlalchemy import insert
from sqlalchemy.engine import make_url

from src.core.config import get_settings
from src.core.security import PasswordHasher
from src.db.session import create_engine
from src.models.enums import Role, ShareLinkKind, UserStatus
from src.models.identity import Profile, User
from src.models.profiles import ShareLink, TrainerProfile

_USERS = 10_000
_SHARE_CODE = "loadteststaticcode0001"


async def seed() -> None:
    settings = get_settings()
    database = make_url(settings.database_url).database or ""
    if not database.endswith("_load"):
        raise SystemExit("Refusing to seed: the database name must end with '_load'.")
    hasher = PasswordHasher(
        time_cost=settings.argon2_time_cost,
        memory_cost_kib=settings.argon2_memory_cost_kib,
        parallelism=settings.argon2_parallelism,
    )
    password_hash = await hasher.hash(environ["LOAD_PASSWORD"])
    accounts: list[tuple[UUID, str, Role]] = [
        (uuid7(), "admin@load.example.com", Role.SUPER_ADMIN),
        (uuid7(), "trainer@load.example.com", Role.TRAINER),
        *((uuid7(), f"user{number}@load.example.com", Role.PLAYER) for number in range(_USERS)),
    ]
    trainer_id = accounts[1][0]
    engine = create_engine(settings.database_url)
    async with engine.begin() as connection:
        await connection.execute(
            insert(User),
            [
                {
                    "id": user_id,
                    "email": email,
                    "password_hash": password_hash,
                    "role": role,
                    "status": UserStatus.ACTIVE,
                    "is_email_verified": True,
                }
                for user_id, email, role in accounts
            ],
        )
        await connection.execute(
            insert(Profile),
            [
                {"user_id": user_id, "first_name": "Load", "last_name": "User"}
                for user_id, _, _ in accounts
            ],
        )
        await connection.execute(
            insert(TrainerProfile),
            [{"user_id": trainer_id, "business_name": "Load Academy", "slug": "load-academy"}],
        )
        await connection.execute(
            insert(ShareLink),
            [
                {
                    "id": uuid7(),
                    "code": _SHARE_CODE,
                    "trainer_id": trainer_id,
                    "created_by": trainer_id,
                    "kind": ShareLinkKind.PLAYER_STATIC,
                }
            ],
        )
    await engine.dispose()


if __name__ == "__main__":
    run(seed())
