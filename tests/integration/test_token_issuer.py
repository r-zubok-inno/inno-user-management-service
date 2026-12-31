from datetime import timedelta

from pytest import mark
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.config import Settings
from src.core.ports import JobName
from src.core.security import PasswordHasher, hash_token
from src.models.enums import OneTimeTokenPurpose
from src.repositories.one_time_tokens import OneTimeTokenRepository
from src.services.token_issuer import OneTimeTokenIssuer
from tests.fakes.clock import FrozenClock
from tests.fakes.queue import InMemoryJobQueue
from tests.helpers import create_user, delivery_ciphertext_of, read, reveal_token

pytestmark = mark.integration


async def test__token_issuer__stores_hash_payload_and_enqueues_by_row_id(
    db_session: AsyncSession, hasher: PasswordHasher, settings: Settings, clock: FrozenClock
) -> None:
    user = await create_user(db_session, hasher)
    queue = InMemoryJobQueue()
    issuer = OneTimeTokenIssuer(
        tokens=OneTimeTokenRepository(db_session),
        queue=queue,
        clock=clock,
        delivery_key=settings.delivery_encryption_key.get_secret_value(),
    )

    async with db_session.begin():
        ott_id = await issuer.issue(
            user.id,
            OneTimeTokenPurpose.EMAIL_CHANGE,
            timedelta(hours=24),
            JobName.SEND_EMAIL_CHANGE,
            payload={"new_email": "new@example.com"},
        )
    await queue.flush()

    row = await read(db_session, lambda s: OneTimeTokenRepository(s).get_by_id(ott_id))
    raw = await reveal_token(db_session, settings, queue, JobName.SEND_EMAIL_CHANGE)
    assert row is not None
    assert row.token_hash == hash_token(raw)
    assert row.payload == {"new_email": "new@example.com"}
    assert row.expires_at == clock.now() + timedelta(hours=24)
    assert queue.sent[0].job_id == f"send_email_change:{ott_id}"
    assert queue.sent[0].kwargs == {"ott_id": str(ott_id)}
    assert await delivery_ciphertext_of(db_session, ott_id) is not None


async def test__token_issuer__second_issue_supersedes_the_first(
    db_session: AsyncSession, hasher: PasswordHasher, settings: Settings, clock: FrozenClock
) -> None:
    user = await create_user(db_session, hasher)
    issuer = OneTimeTokenIssuer(
        tokens=OneTimeTokenRepository(db_session),
        queue=InMemoryJobQueue(),
        clock=clock,
        delivery_key=settings.delivery_encryption_key.get_secret_value(),
    )
    purpose = OneTimeTokenPurpose.EMAIL_VERIFY
    job = JobName.SEND_VERIFICATION_EMAIL

    async with db_session.begin():
        first = await issuer.issue(user.id, purpose, timedelta(hours=1), job)
        second = await issuer.issue(user.id, purpose, timedelta(hours=1), job)

    old = await read(db_session, lambda s: OneTimeTokenRepository(s).get_by_id(first))
    assert old is not None
    assert old.used_at is not None
    assert old.delivery_ciphertext is None
    assert first != second
