from collections.abc import Callable
from dataclasses import dataclass

from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncEngine

from src.core.config import Settings
from src.core.ports import Clock, JobQueue, ObjectStorage, RsvpGateway
from src.core.security import AccessTokenCodec, PasswordHasher
from src.db.session import SessionFactory


@dataclass
class AppState:
    settings: Settings
    session_factory: SessionFactory
    redis: Redis
    clock: Clock
    hasher: PasswordHasher
    codec: AccessTokenCodec
    job_queue_factory: Callable[[], JobQueue]
    object_storage: ObjectStorage
    rsvp: RsvpGateway
    engine: AsyncEngine | None = None
