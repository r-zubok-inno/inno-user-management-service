from collections.abc import Callable
from dataclasses import dataclass

from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncEngine

from src.core.config import Settings
from src.core.ports import (
    CampSubmissionReader,
    Clock,
    JobQueue,
    ObjectStorage,
    PurchaseGateway,
    RsvpGateway,
)
from src.core.security import AccessTokenCodec, PasswordHasher
from src.db.session import SessionFactory
from src.services.factory import ServiceDeps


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
    purchases: PurchaseGateway
    camps: CampSubmissionReader
    engine: AsyncEngine | None = None

    def service_deps(self) -> ServiceDeps:
        return ServiceDeps(
            clock=self.clock,
            settings=self.settings,
            hasher=self.hasher,
            codec=self.codec,
            redis=self.redis,
            storage=self.object_storage,
            rsvp=self.rsvp,
            purchases=self.purchases,
            camps=self.camps,
        )
