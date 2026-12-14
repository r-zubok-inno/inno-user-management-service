from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from uuid import UUID, uuid7

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.config import Settings
from src.core.ports import JobName
from src.core.security import PasswordHasher, decrypt_delivery
from src.models.enums import Role, UserStatus
from src.models.identity import OneTimeToken, Profile, User
from tests.conftest import STRONG_PASSWORD
from tests.fakes.queue import InMemoryJobQueue


async def create_user(
    session: AsyncSession,
    hasher: PasswordHasher,
    *,
    email: str = "player@example.com",
    password: str = STRONG_PASSWORD,
    role: Role = Role.PLAYER,
    status: UserStatus = UserStatus.ACTIVE,
    must_change_password: bool = False,
    email_verified: bool = False,
    username: str | None = None,
) -> User:
    user = User(
        id=uuid7(),
        email=email,
        username=username,
        password_hash=await hasher.hash(password),
        role=role,
        status=status,
        must_change_password=must_change_password,
        is_email_verified=email_verified,
    )
    async with session.begin():
        session.add(user)
        await session.flush()  # no ORM relationship, so order the FK parent first
        session.add(Profile(user_id=user.id, first_name="Test", last_name="User", timezone="UTC"))
    return user


async def read[T](session: AsyncSession, query: Callable[[AsyncSession], Awaitable[T]]) -> T:
    """Run a read inside begin() so autobegin never blocks a later service transaction."""
    async with session.begin():
        return await query(session)


def at(base: datetime, **delta: int) -> datetime:
    return base + timedelta(**delta)


async def sent_ott_id(queue: InMemoryJobQueue, job: JobName) -> UUID:
    return UUID(
        str(next(item for item in reversed(queue.sent) if item.job is job).kwargs["ott_id"])
    )


async def delivery_ciphertext_of(session: AsyncSession, ott_id: UUID) -> bytes | None:
    """Fresh column read (a column select bypasses the identity map)."""

    async def query(inner: AsyncSession) -> bytes | None:
        statement = select(OneTimeToken.delivery_ciphertext).where(OneTimeToken.id == ott_id)
        return (await inner.execute(statement)).scalar_one()

    return await read(session, query)


async def reveal_token(
    session: AsyncSession, settings: Settings, queue: InMemoryJobQueue, job: JobName
) -> str:
    """What the email job would put in the link: decrypt the latest queued row's token."""
    ott_id = await sent_ott_id(queue, job)
    blob = await delivery_ciphertext_of(session, ott_id)
    assert blob is not None
    token = decrypt_delivery(
        settings.delivery_encryption_key.get_secret_value(), blob, row_id=ott_id
    )
    assert token is not None
    return token
