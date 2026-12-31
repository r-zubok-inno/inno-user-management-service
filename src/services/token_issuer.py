from collections.abc import Mapping
from datetime import timedelta
from uuid import UUID, uuid7

from src.core.ports import Clock, JobName, JobQueue
from src.core.security import encrypt_delivery, generate_opaque_token, hash_token
from src.models.enums import OneTimeTokenPurpose
from src.models.identity import OneTimeToken
from src.repositories.one_time_tokens import OneTimeTokenRepository


class OneTimeTokenIssuer:
    """Issues a one-time token and queues its email. Never opens a transaction."""

    def __init__(
        self, *, tokens: OneTimeTokenRepository, queue: JobQueue, clock: Clock, delivery_key: str
    ) -> None:
        self._tokens = tokens
        self._queue = queue
        self._clock = clock
        self._delivery_key = delivery_key

    async def issue(
        self,
        user_id: UUID,
        purpose: OneTimeTokenPurpose,
        ttl: timedelta,
        job: JobName,
        *,
        payload: Mapping[str, str] | None = None,
    ) -> UUID:
        now = self._clock.now()
        raw_token = generate_opaque_token()
        ott_id = uuid7()
        await self._tokens.supersede_open(user_id, purpose, now)
        self._tokens.add(
            OneTimeToken(
                id=ott_id,
                user_id=user_id,
                purpose=purpose,
                token_hash=hash_token(raw_token),
                payload=dict(payload) if payload else None,
                delivery_ciphertext=encrypt_delivery(self._delivery_key, raw_token, row_id=ott_id),
                expires_at=now + ttl,
            )
        )
        # Decision A2: the job gets the row id only; the encrypted token stays on the row.
        self._queue.enqueue_after_commit(job, job_id=f"{job.value}:{ott_id}", ott_id=str(ott_id))
        return ott_id
