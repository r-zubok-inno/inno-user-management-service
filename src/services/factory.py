from dataclasses import dataclass
from datetime import timedelta

from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.config import Settings
from src.core.ports import Clock, JobQueue, ObjectStorage, RsvpGateway
from src.core.rate_limit import RateLimiter
from src.core.security import AccessTokenCodec, PasswordHasher
from src.db.session import UnitOfWork
from src.repositories.audit import AuditRepository
from src.repositories.one_time_tokens import OneTimeTokenRepository
from src.repositories.refresh_tokens import RefreshTokenRepository
from src.repositories.tenancy import TenancyRepository
from src.repositories.users import UserRepository
from src.services.audit import AuditService
from src.services.auth import AuthService
from src.services.contexts import ContextService
from src.services.principal_cache import PrincipalCache
from src.services.profile import ProfileService
from src.services.sessions import SessionService
from src.services.tenancy import TenantContextService
from src.services.token_issuer import OneTimeTokenIssuer


def build_auth_service(
    *,
    session: AsyncSession,
    queue: JobQueue,
    clock: Clock,
    hasher: PasswordHasher,
    codec: AccessTokenCodec,
    redis: Redis,
    settings: Settings,
) -> AuthService:
    """Single construction point used by the API dependencies and by tests."""
    refresh_tokens = RefreshTokenRepository(session)
    audit = AuditService(AuditRepository(session), clock)
    sessions = SessionService(
        tokens=refresh_tokens,
        audit=audit,
        codec=codec,
        clock=clock,
        refresh_ttl=settings.refresh_ttl,
        grace=timedelta(seconds=settings.refresh_grace_seconds),
    )
    return AuthService(
        uow=UnitOfWork(session, queue),
        issuer=OneTimeTokenIssuer(
            tokens=OneTimeTokenRepository(session),
            queue=queue,
            clock=clock,
            delivery_key=settings.delivery_encryption_key.get_secret_value(),
        ),
        users=UserRepository(session),
        refresh_tokens=refresh_tokens,
        one_time_tokens=OneTimeTokenRepository(session),
        audit=audit,
        sessions=sessions,
        tenancy=TenantContextService(TenancyRepository(session)),
        hasher=hasher,
        limiter=RateLimiter(redis, clock),
        principal_cache=PrincipalCache(redis, ttl_seconds=settings.principal_cache_ttl_seconds),
        clock=clock,
        settings=settings,
    )


def build_profile_service(*, session: AsyncSession, queue: JobQueue) -> ProfileService:
    return ProfileService(uow=UnitOfWork(session, queue), users=UserRepository(session))


@dataclass(frozen=True)
class ServiceDeps:
    clock: Clock
    settings: Settings
    hasher: PasswordHasher
    codec: AccessTokenCodec
    redis: Redis
    storage: ObjectStorage
    rsvp: RsvpGateway


class ServiceBuilder:
    """One construction point per request for every service added after P1."""

    def __init__(self, *, session: AsyncSession, queue: JobQueue, deps: ServiceDeps) -> None:
        self._session = session
        self._queue = queue
        self._deps = deps

    def contexts(self) -> ContextService:
        return ContextService(
            uow=self._uow(),
            tenancy=TenancyRepository(self._session),
            storage=self._deps.storage,
        )

    def _uow(self) -> UnitOfWork:
        return UnitOfWork(self._session, self._queue)

    def _issuer(self) -> OneTimeTokenIssuer:
        return OneTimeTokenIssuer(
            tokens=OneTimeTokenRepository(self._session),
            queue=self._queue,
            clock=self._deps.clock,
            delivery_key=self._deps.settings.delivery_encryption_key.get_secret_value(),
        )

    def _cache(self) -> PrincipalCache:
        return PrincipalCache(
            self._deps.redis, ttl_seconds=self._deps.settings.principal_cache_ttl_seconds
        )

    def _audit(self) -> AuditService:
        return AuditService(AuditRepository(self._session), self._deps.clock)
