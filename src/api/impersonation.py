from uuid import UUID

from fastapi import Request, Response
from sqlalchemy.exc import SQLAlchemyError
from starlette.middleware.base import RequestResponseEndpoint
from structlog import get_logger

from src.api.deps import get_request_context
from src.api.errors import domain_error_response
from src.api.state import AppState
from src.core.errors import DomainError, ErrorCode
from src.core.security import AccessClaims, ExpiredTokenError
from src.repositories.audit import AuditRepository
from src.services.audit import AuditService

IMPERSONATED_BY_HEADER = "X-Impersonated-By"
_logger = get_logger(__name__)


async def impersonation_audit_middleware(
    request: Request, call_next: RequestResponseEndpoint
) -> Response:
    """Fail-closed (architect section 3): no audit row, no handler.

    The token is decoded here without any DB read. Whether the session is still open is the
    job of `get_principal`; a request on a closed session is audited and then rejected.
    """
    state: AppState = request.app.state.app_state
    claims = _impersonation_claims(request, state)
    if claims is None or claims.act is None:
        return await call_next(request)
    try:
        await _record_request(request, state, claims, claims.act)
    # asyncpg connect failures and timeouts are OSError, which SQLAlchemy does not wrap.
    except (SQLAlchemyError, OSError) as exc:
        _logger.error("impersonation.audit_failed", exc_info=exc)
        return domain_error_response(
            request, DomainError(ErrorCode.AUDIT_UNAVAILABLE, "Audit is unavailable.")
        )
    response = await call_next(request)
    response.headers[IMPERSONATED_BY_HEADER] = str(claims.act)
    return response


def _impersonation_claims(request: Request, state: AppState) -> AccessClaims | None:
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not token:
        return None
    try:
        claims = state.codec.decode(token)
    except ExpiredTokenError as expired:
        # Audited (NFR-007), but only for one session length: an old token must not be able
        # to grow the append-only audit log forever.
        audit_until = expired.claims.expires_at + state.settings.impersonation_ttl
        if state.clock.now() >= audit_until:
            return None
        claims = expired.claims
    except DomainError:
        return None  # the route dependency produces the 401
    return claims if claims.act is not None else None


async def _record_request(
    request: Request, state: AppState, claims: AccessClaims, admin_id: UUID
) -> None:
    ctx = get_request_context(request, state)
    async with state.session_factory() as session, session.begin():
        AuditService(AuditRepository(session), state.clock).record(
            "impersonation.request",
            actor_user_id=claims.user_id,
            act_user_id=admin_id,
            target_type="user",
            target_id=claims.user_id,
            metadata={"method": request.method, "path": request.url.path},
            ctx=ctx,
        )
