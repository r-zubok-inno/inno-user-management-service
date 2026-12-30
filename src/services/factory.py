from dataclasses import dataclass
from datetime import timedelta

from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.config import Settings
from src.core.ports import (
    CampSubmissionReader,
    Clock,
    JobQueue,
    ObjectStorage,
    PurchaseGateway,
    RsvpGateway,
)
from src.core.rate_limit import RateLimiter
from src.core.security import AccessTokenCodec, PasswordHasher
from src.db.session import UnitOfWork
from src.integrations.local_commerce import LocalPurchaseGateway
from src.repositories.admin import AdminRepository
from src.repositories.approvals import ApprovalRepository
from src.repositories.audit import AuditRepository
from src.repositories.availability import AvailabilityRepository
from src.repositories.branding import BrandingRepository
from src.repositories.coaches import CoachRepository
from src.repositories.content import ContentRepository
from src.repositories.erasure import ErasureRepository
from src.repositories.events import EventRepository
from src.repositories.idempotency import IdempotencyRepository
from src.repositories.impersonation import ImpersonationRepository
from src.repositories.one_time_tokens import OneTimeTokenRepository
from src.repositories.payment_methods import PaymentMethodRepository
from src.repositories.players import PlayerRepository
from src.repositories.refresh_tokens import RefreshTokenRepository
from src.repositories.share_links import ShareLinkRepository
from src.repositories.tenancy import TenancyRepository
from src.repositories.users import UserRepository
from src.services.admin import AdminService
from src.services.approvals import ApprovalService
from src.services.audit import AuditService
from src.services.auth import AuthService
from src.services.availability import AvailabilityService
from src.services.avatars import AvatarService
from src.services.branding import BrandingService
from src.services.child_login import ChildLoginService
from src.services.coaches import CoachService
from src.services.commitments import CommitmentGuard
from src.services.content import ContentService
from src.services.contexts import ContextService
from src.services.email_change import EmailChangeService
from src.services.erasure import ErasureService
from src.services.events import EventService
from src.services.impersonation import ImpersonationService
from src.services.payment_methods import PaymentMethodService
from src.services.players import PlayerService
from src.services.principal_cache import PrincipalCache
from src.services.profile import ProfileService
from src.services.registration import RegistrationService
from src.services.rsvps import RsvpService
from src.services.sessions import SessionService
from src.services.share_links import ShareLinkService
from src.services.tenancy import TenantContextService
from src.services.token_issuer import OneTimeTokenIssuer
from src.services.trainer_players import TrainerPlayersService


@dataclass(frozen=True)
class ServiceDeps:
    clock: Clock
    settings: Settings
    hasher: PasswordHasher
    codec: AccessTokenCodec
    redis: Redis
    storage: ObjectStorage
    rsvp: RsvpGateway
    purchases: PurchaseGateway
    camps: CampSubmissionReader


class ServiceBuilder:
    """One construction point per request for every service added after P1."""

    def __init__(self, *, session: AsyncSession, queue: JobQueue, deps: ServiceDeps) -> None:
        self._session = session
        self._queue = queue
        self._deps = deps

    def auth(self) -> AuthService:
        deps = self._deps
        audit = self._audit()
        refresh_tokens = RefreshTokenRepository(self._session)
        sessions = self._session_service()
        return AuthService(
            uow=self._uow(),
            issuer=self._issuer(),
            users=UserRepository(self._session),
            refresh_tokens=refresh_tokens,
            one_time_tokens=OneTimeTokenRepository(self._session),
            impersonations=ImpersonationRepository(self._session),
            audit=audit,
            sessions=sessions,
            tenancy=TenantContextService(TenancyRepository(self._session)),
            hasher=deps.hasher,
            limiter=RateLimiter(deps.redis, deps.clock),
            principal_cache=self._cache(),
            clock=deps.clock,
            settings=deps.settings,
        )

    def approvals(self) -> ApprovalService:
        return ApprovalService(
            uow=self._uow(),
            queue=self._queue,
            approvals=ApprovalRepository(self._session),
            idempotency=IdempotencyRepository(self._session),
            users=UserRepository(self._session),
            players=PlayerRepository(self._session),
            purchases=self._purchases(),
            audit=self._audit(),
            clock=self._deps.clock,
        )

    def profile(self) -> ProfileService:
        return ProfileService(
            uow=self._uow(),
            users=UserRepository(self._session),
            storage=self._deps.storage,
            players=PlayerRepository(self._session),
        )

    def avatars(self) -> AvatarService:
        return AvatarService(
            uow=self._uow(),
            users=UserRepository(self._session),
            storage=self._deps.storage,
        )

    def branding(self) -> BrandingService:
        return BrandingService(
            uow=self._uow(),
            branding=BrandingRepository(self._session),
            users=UserRepository(self._session),
            storage=self._deps.storage,
            redis=self._deps.redis,
            audit=self._audit(),
        )

    def email_change(self) -> EmailChangeService:
        deps = self._deps
        return EmailChangeService(
            uow=self._uow(),
            users=UserRepository(self._session),
            players=PlayerRepository(self._session),
            refresh_tokens=RefreshTokenRepository(self._session),
            one_time_tokens=OneTimeTokenRepository(self._session),
            issuer=self._issuer(),
            audit=self._audit(),
            hasher=deps.hasher,
            limiter=RateLimiter(deps.redis, deps.clock),
            principal_cache=self._cache(),
            clock=deps.clock,
            ttl=timedelta(hours=deps.settings.email_change_ttl_hours),
        )

    def availability(self) -> AvailabilityService:
        return AvailabilityService(
            uow=self._uow(),
            availability=AvailabilityRepository(self._session),
            players=PlayerRepository(self._session),
            coaches=CoachRepository(self._session),
            users=UserRepository(self._session),
        )

    def coaches(self) -> CoachService:
        return CoachService(
            uow=self._uow(),
            coaches=CoachRepository(self._session),
            users=UserRepository(self._session),
            audit=self._audit(),
            principal_cache=self._cache(),
        )

    def contexts(self) -> ContextService:
        return ContextService(
            uow=self._uow(),
            tenancy=TenancyRepository(self._session),
            storage=self._deps.storage,
        )

    def content(self) -> ContentService:
        return ContentService(uow=self._uow(), content=ContentRepository(self._session))

    def events(self) -> EventService:
        return EventService(
            uow=self._uow(),
            events=EventRepository(self._session),
            users=UserRepository(self._session),
            audit=self._audit(),
            clock=self._deps.clock,
        )

    def rsvps(self) -> RsvpService:
        return RsvpService(
            uow=self._uow(),
            events=EventRepository(self._session),
            players=PlayerRepository(self._session),
            users=UserRepository(self._session),
            approvals=self.approvals(),
            purchases=self._purchases(),
            audit=self._audit(),
            clock=self._deps.clock,
        )

    def payment_methods(self) -> PaymentMethodService:
        return PaymentMethodService(
            uow=self._uow(),
            methods=PaymentMethodRepository(self._session),
            users=UserRepository(self._session),
            audit=self._audit(),
        )

    def players(self) -> PlayerService:
        return PlayerService(
            uow=self._uow(),
            players=PlayerRepository(self._session),
            users=UserRepository(self._session),
            tenancy=TenancyRepository(self._session),
            refresh_tokens=RefreshTokenRepository(self._session),
            audit=self._audit(),
            rsvp=self._deps.rsvp,
            principal_cache=self._cache(),
            clock=self._deps.clock,
        )

    def child_logins(self) -> ChildLoginService:
        return ChildLoginService(
            uow=self._uow(),
            users=UserRepository(self._session),
            players=PlayerRepository(self._session),
            player_service=self.players(),
            hasher=self._deps.hasher,
            issuer=self._issuer(),
            audit=self._audit(),
            verify_ttl=timedelta(hours=self._deps.settings.email_verify_ttl_hours),
        )

    def share_links(self) -> ShareLinkService:
        return ShareLinkService(
            uow=self._uow(),
            links=ShareLinkRepository(self._session),
            coaches=CoachRepository(self._session),
            users=UserRepository(self._session),
            storage=self._deps.storage,
            clock=self._deps.clock,
        )

    def registration(self) -> RegistrationService:
        return RegistrationService(
            uow=self._uow(),
            queue=self._queue,
            users=UserRepository(self._session),
            links=ShareLinkRepository(self._session),
            players=PlayerRepository(self._session),
            coaches=CoachRepository(self._session),
            sessions=self._session_service(),
            hasher=self._deps.hasher,
            issuer=self._issuer(),
            audit=self._audit(),
            limiter=RateLimiter(self._deps.redis, self._deps.clock),
            principal_cache=self._cache(),
            clock=self._deps.clock,
            camps=self._deps.camps,
            verify_ttl=timedelta(hours=self._deps.settings.email_verify_ttl_hours),
        )

    def trainer_players(self) -> TrainerPlayersService:
        return TrainerPlayersService(
            uow=self._uow(),
            players=PlayerRepository(self._session),
            commitments=CommitmentGuard(self._deps.rsvp),
            audit=self._audit(),
            principal_cache=self._cache(),
        )

    def impersonation(self) -> ImpersonationService:
        return ImpersonationService(
            uow=self._uow(),
            users=UserRepository(self._session),
            impersonations=ImpersonationRepository(self._session),
            sessions=self._session_service(),
            tenancy=TenantContextService(TenancyRepository(self._session)),
            audit=self._audit(),
            clock=self._deps.clock,
            ttl=self._deps.settings.impersonation_ttl,
        )

    def admin(self) -> AdminService:
        deps = self._deps
        return AdminService(
            uow=self._uow(),
            users=UserRepository(self._session),
            admin=AdminRepository(self._session),
            refresh_tokens=RefreshTokenRepository(self._session),
            impersonations=ImpersonationRepository(self._session),
            tenancy=TenancyRepository(self._session),
            issuer=self._issuer(),
            audit=self._audit(),
            limiter=RateLimiter(deps.redis, deps.clock),
            hasher=deps.hasher,
            principal_cache=self._cache(),
            erasure=self._erasure(),
            clock=deps.clock,
            settings=deps.settings,
        )

    def _purchases(self) -> PurchaseGateway:
        gateway = self._deps.purchases
        if isinstance(gateway, LocalPurchaseGateway):
            return gateway.joined(self._session)
        return gateway

    def _erasure(self) -> ErasureService:
        deps = self._deps
        return ErasureService(
            uow=self._uow(),
            queue=self._queue,
            users=UserRepository(self._session),
            erasure=ErasureRepository(self._session),
            refresh_tokens=RefreshTokenRepository(self._session),
            impersonations=ImpersonationRepository(self._session),
            tenancy=TenancyRepository(self._session),
            audit=self._audit(),
            hasher=deps.hasher,
            principal_cache=self._cache(),
            clock=deps.clock,
            settings=deps.settings,
            forget_public_branding=self.branding().forget_public,
        )

    def _session_service(self) -> SessionService:
        deps = self._deps
        return SessionService(
            tokens=RefreshTokenRepository(self._session),
            audit=self._audit(),
            codec=deps.codec,
            clock=deps.clock,
            refresh_ttl=deps.settings.refresh_ttl,
            grace=timedelta(seconds=deps.settings.refresh_grace_seconds),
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
