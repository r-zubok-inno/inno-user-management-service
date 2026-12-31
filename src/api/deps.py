from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Annotated
from uuid import UUID

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.state import AppState
from src.core.context import RequestContext
from src.core.errors import DomainError, ErrorCode
from src.core.ports import JobQueue
from src.core.rate_limit import (
    DEFAULT_PER_IP,
    DEFAULT_PER_PRINCIPAL,
    REGISTER_PER_IP,
    RateLimiter,
)
from src.core.security import AccessClaims, ExpiredTokenError, hmac_hash
from src.models.enums import Role, UserStatus
from src.repositories.impersonation import ImpersonationRepository
from src.repositories.players import PlayerRepository
from src.repositories.tenancy import TenancyRepository
from src.repositories.users import UserRepository
from src.services.auth import AuthService
from src.services.factory import ServiceBuilder
from src.services.principal_cache import PrincipalCache, PrincipalState
from src.services.profile import ProfileService
from src.services.tenancy import TenantContextService

_bearer = HTTPBearer(auto_error=False)
_UNKNOWN_CLIENT_IP = "unknown"  # clientless requests share one rate-limit bucket on purpose


@dataclass(frozen=True)
class Principal:
    user_id: UUID
    role: Role
    trainer_id: UUID | None
    family_id: UUID
    act: UUID | None
    must_change_password: bool
    email_verified: bool
    context_valid: bool


@dataclass(frozen=True)
class TenantScope:
    trainer_id: UUID


@dataclass(frozen=True)
class SuperAdminScope:
    """Explicit marker: this endpoint is cross-tenant on purpose (FR-012)."""


def get_state(request: Request) -> AppState:
    state: AppState = request.app.state.app_state
    return state


StateDep = Annotated[AppState, Depends(get_state)]


async def get_session(state: StateDep) -> AsyncIterator[AsyncSession]:
    async with state.session_factory() as session:
        yield session


SessionDep = Annotated[AsyncSession, Depends(get_session)]


def get_request_context(request: Request, state: StateDep) -> RequestContext:
    ip = request.client.host if request.client else _UNKNOWN_CLIENT_IP
    user_agent = request.headers.get("user-agent", "")
    salt = state.settings.hash_salt.get_secret_value()
    return RequestContext(
        ip=ip,
        ip_hash=hmac_hash(ip, salt),
        ua_hash=hmac_hash(user_agent, salt) if user_agent else None,
        request_id=str(getattr(request.state, "request_id", "")) or None,
    )


RequestContextDep = Annotated[RequestContext, Depends(get_request_context)]


def get_request_metadata(request: Request) -> dict[str, str]:
    """Audit metadata of a request. Every `impersonation.request` row must have this shape."""
    return {"method": request.method, "path": request.url.path}


async def ip_rate_limit(state: StateDep, ctx: RequestContextDep) -> None:
    """Default limit for unauthenticated routes (decision A3)."""
    await RateLimiter(state.redis, state.clock).hit(DEFAULT_PER_IP, ctx.ip)


async def register_rate_limit(state: StateDep, ctx: RequestContextDep) -> None:
    """Stricter than the default: hashes passwords and can reveal registered emails (P2-D18)."""
    await RateLimiter(state.redis, state.clock).hit(REGISTER_PER_IP, ctx.ip)


def get_job_queue(state: StateDep) -> JobQueue:
    return state.job_queue_factory()  # one buffer per request (FastAPI caches the dependency)


async def get_auth_service(
    state: StateDep, session: SessionDep, queue: Annotated[JobQueue, Depends(get_job_queue)]
) -> AuthService:
    return ServiceBuilder(session=session, queue=queue, deps=state.service_deps()).auth()


async def get_profile_service(
    state: StateDep, session: SessionDep, queue: Annotated[JobQueue, Depends(get_job_queue)]
) -> ProfileService:
    return ServiceBuilder(session=session, queue=queue, deps=state.service_deps()).profile()


async def get_principal(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
    state: StateDep,
    session: SessionDep,
) -> Principal:
    """Authenticated caller WITHOUT the forced-password-change gate.

    Used by GET /me, POST /me/password and POST /auth/logout only.
    """
    if credentials is None:
        raise _unauthenticated()
    try:
        claims = state.codec.decode(credentials.credentials)
    except ExpiredTokenError as expired:
        if expired.claims.act is not None:
            # Raises IMPERSONATION_EXPIRED unless the session is still open.
            await _require_open_impersonation(state, session, expired.claims, expired.claims.act)
        raise
    # Never cached (01.12#1): a deactivation must bite even if cache invalidation was lost.
    async with session.begin():
        status = await UserRepository(session).get_status(claims.user_id)
    if status is not UserStatus.ACTIVE:
        raise _unauthenticated()
    user_state = await _load_state(state, session, claims.user_id, claims.trainer_id)
    if user_state is None or user_state.role is not claims.role:
        raise _unauthenticated()
    if claims.act is not None:
        await _require_open_impersonation(state, session, claims, claims.act)
    await RateLimiter(state.redis, state.clock).hit(DEFAULT_PER_PRINCIPAL, str(claims.user_id))
    return Principal(
        user_id=claims.user_id,
        role=user_state.role,
        trainer_id=claims.trainer_id,
        family_id=claims.family_id,
        act=claims.act,
        must_change_password=user_state.must_change_password,
        email_verified=user_state.email_verified,
        context_valid=user_state.context_valid,
    )


async def get_gated_principal(principal: Annotated[Principal, Depends(get_principal)]) -> Principal:
    if principal.must_change_password:
        raise DomainError(ErrorCode.PASSWORD_CHANGE_REQUIRED, "Password change required.")
    return principal


async def get_optional_principal(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
    state: StateDep,
    session: SessionDep,
) -> Principal | None:
    """None only without an Authorization header: a bad one is 401, never anonymous."""
    if "authorization" not in request.headers:
        return None
    return await get_gated_principal(await get_principal(credentials, state, session))


# Invariant (TASK-002 R-01): no super_admin bypass. Admin acts as a parent only via impersonation.
def require_role(*roles: Role) -> Callable[[Principal], Awaitable[Principal]]:
    async def dependency(
        principal: Annotated[Principal, Depends(get_gated_principal)],
    ) -> Principal:
        if principal.role not in roles:
            raise DomainError(ErrorCode.FORBIDDEN, "Operation not permitted.")
        return principal

    return dependency


_require_player = require_role(Role.PLAYER)


async def require_parent(
    principal: Annotated[Principal, Depends(_require_player)], session: SessionDep
) -> Principal:
    """Purchases and payment methods are closed to child logins (FR-036).

    Epic-05 routes must use this dependency too.
    """
    async with session.begin():
        is_child = await PlayerRepository(session).is_child_login(principal.user_id)
    if is_child:
        raise DomainError(ErrorCode.CHILD_FORBIDDEN, "Child accounts cannot do this.")
    return principal


async def require_tenant_scope(
    principal: Annotated[Principal, Depends(get_gated_principal)],
) -> TenantScope:
    """Tenant comes from the token only; a stale or foreign context is 404, never 403 (FR-012)."""
    if principal.trainer_id is None or not principal.context_valid:
        raise DomainError(ErrorCode.CONTEXT_NOT_LINKED, "No active link to this trainer.")
    return TenantScope(principal.trainer_id)


async def forbid_impersonation(
    principal: Annotated[Principal, Depends(get_gated_principal)],
) -> None:
    """For actions whose effect outlives the impersonation session, such as creating credentials."""
    _check_if_not_impersonating(principal)


async def forbid_impersonated_admin(
    principal: Annotated[Principal, Depends(get_principal)],
) -> None:
    """Runs before the password gate, so an impersonated caller always gets the same 403."""
    _check_if_not_impersonating(principal)


async def require_admin(
    _: Annotated[None, Depends(forbid_impersonated_admin)],
    principal: Annotated[Principal, Depends(get_gated_principal)],
) -> Principal:
    """An impersonated token never has role super_admin (TASK-003 D-03)."""
    if principal.role is not Role.SUPER_ADMIN:
        raise DomainError(ErrorCode.FORBIDDEN, "Operation not permitted.")
    return principal


async def require_super_admin_scope(
    _: Annotated[Principal, Depends(require_admin)],
) -> SuperAdminScope:
    return SuperAdminScope()


async def _load_state(
    state: AppState, session: AsyncSession, user_id: UUID, trainer_id: UUID | None
) -> PrincipalState | None:
    cache = PrincipalCache(state.redis, ttl_seconds=state.settings.principal_cache_ttl_seconds)
    cached = await cache.get(user_id, trainer_id)
    if cached is not None:
        return cached
    # Read before the DB load: a concurrent invalidation then makes `set` below refuse the write.
    generation = await cache.generation(user_id)
    # Short read transaction on the request session so a later service begin() starts clean.
    async with session.begin():
        user = await UserRepository(session).get_by_id(user_id)
        if user is None:
            return None
        loaded = PrincipalState(
            role=user.role,
            status=user.status,
            must_change_password=user.must_change_password,
            email_verified=user.is_email_verified,
            context_valid=await TenantContextService(TenancyRepository(session)).is_valid(
                user, trainer_id
            ),
        )
    await cache.set(user_id, trainer_id, loaded, generation=generation)
    return loaded


async def _require_open_impersonation(
    state: AppState, session: AsyncSession, claims: AccessClaims, admin_id: UUID
) -> None:
    """Closed, expired or foreign session -> 401 IMPERSONATION_EXPIRED (spec catalogue)."""
    async with session.begin():
        row = await ImpersonationRepository(session).get_open(
            family_id=claims.family_id,
            admin_user_id=admin_id,
            target_user_id=claims.user_id,
            now=state.clock.now(),
        )
    if row is None:
        raise DomainError(ErrorCode.IMPERSONATION_EXPIRED, "Impersonation session ended.")


def _check_if_not_impersonating(principal: Principal) -> None:
    if principal.act is not None:
        raise DomainError(ErrorCode.IMPERSONATION_FORBIDDEN, "Not available while impersonating.")


def _unauthenticated() -> DomainError:
    return DomainError(ErrorCode.UNAUTHENTICATED, "Authentication required.")
