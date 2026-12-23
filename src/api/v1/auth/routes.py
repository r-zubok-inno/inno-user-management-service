from http import HTTPStatus
from typing import Annotated

from fastapi import APIRouter, Depends, Response

from src.api.deps import (
    Principal,
    RequestContextDep,
    get_auth_service,
    get_gated_principal,
    get_principal,
    ip_rate_limit,
    require_role,
)
from src.api.providers import get_impersonation_service
from src.api.v1.auth.schemas import (
    AcceptedResponse,
    AuthResponse,
    LoginRequest,
    LogoutRequest,
    PasswordResetConfirm,
    PasswordResetRequest,
    RefreshRequest,
    SetupRequest,
    SwitchContextRequest,
    TokenPair,
    VerifyEmailRequest,
    to_auth_response,
    to_token_pair,
)
from src.api.v1.common.responses import error_responses
from src.core.errors import DomainError, ErrorCode
from src.models.enums import Role
from src.services.auth import AuthService
from src.services.impersonation import ImpersonationService

router = APIRouter(prefix="/auth", tags=["auth"])

_AuthServiceDep = Annotated[AuthService, Depends(get_auth_service)]
_ACCEPTED = AcceptedResponse()


@router.post(
    "/login",
    response_model=AuthResponse,
    summary="Sign in",
    operation_id="auth_login",
    responses=error_responses(
        ErrorCode.INVALID_CREDENTIALS, ErrorCode.VALIDATION_ERROR, ErrorCode.RATE_LIMITED
    ),
)
async def login(
    body: LoginRequest, ctx: RequestContextDep, service: _AuthServiceDep
) -> AuthResponse:
    result = await service.login(body.identifier, body.password, ctx)
    return to_auth_response(result.user, result.tokens)


@router.post(
    "/refresh",
    response_model=TokenPair,
    summary="Rotate the refresh token",
    operation_id="auth_refresh",
    description="Retry the same request within 5 s on network failure; later it counts as theft.",
    dependencies=[Depends(ip_rate_limit)],
    responses=error_responses(
        ErrorCode.REFRESH_INVALID, ErrorCode.REFRESH_REUSE_DETECTED, ErrorCode.RATE_LIMITED
    ),
)
async def refresh(
    body: RefreshRequest, ctx: RequestContextDep, service: _AuthServiceDep
) -> TokenPair:
    return to_token_pair(await service.refresh(body.refresh_token, ctx))


@router.post(
    "/logout",
    status_code=HTTPStatus.NO_CONTENT,
    response_class=Response,
    summary="Sign out",
    operation_id="auth_logout",
    responses=error_responses(ErrorCode.UNAUTHENTICATED),
)
async def logout(
    body: LogoutRequest,
    principal: Annotated[Principal, Depends(get_principal)],
    ctx: RequestContextDep,
    service: _AuthServiceDep,
) -> Response:
    await service.logout(principal.user_id, body.refresh_token, ctx)
    return Response(status_code=HTTPStatus.NO_CONTENT)


@router.post(
    "/switch-context",
    response_model=TokenPair,
    summary="Act under another linked trainer",
    operation_id="auth_switch_context",
    description="Replaces BOTH tokens. The presented refresh token must belong to this session.",
    responses=error_responses(
        ErrorCode.UNAUTHENTICATED,
        ErrorCode.REFRESH_INVALID,
        ErrorCode.REFRESH_REUSE_DETECTED,
        ErrorCode.FORBIDDEN,
        ErrorCode.CONTEXT_NOT_LINKED,
    ),
)
async def switch_context(
    body: SwitchContextRequest,
    principal: Annotated[Principal, Depends(require_role(Role.PLAYER, Role.COACH))],
    ctx: RequestContextDep,
    service: _AuthServiceDep,
) -> TokenPair:
    tokens = await service.switch_context(
        user_id=principal.user_id,
        family_id=principal.family_id,
        presented=body.refresh_token,
        trainer_id=body.trainer_id,
        ctx=ctx,
    )
    return to_token_pair(tokens)


@router.post(
    "/password-reset/request",
    status_code=HTTPStatus.ACCEPTED,
    response_model=AcceptedResponse,
    summary="Request a password reset",
    operation_id="auth_password_reset_request",
    responses=error_responses(ErrorCode.RATE_LIMITED, ErrorCode.VALIDATION_ERROR),
)
async def password_reset_request(
    body: PasswordResetRequest, service: _AuthServiceDep
) -> AcceptedResponse:
    await service.request_password_reset(str(body.email))
    return _ACCEPTED


@router.post(
    "/password-reset/confirm",
    status_code=HTTPStatus.NO_CONTENT,
    response_class=Response,
    summary="Confirm a password reset",
    operation_id="auth_password_reset_confirm",
    dependencies=[Depends(ip_rate_limit)],
    responses=error_responses(
        ErrorCode.TOKEN_INVALID, ErrorCode.WEAK_PASSWORD, ErrorCode.RATE_LIMITED
    ),
)
async def password_reset_confirm(body: PasswordResetConfirm, service: _AuthServiceDep) -> Response:
    await service.confirm_password_reset(body.token, body.new_password)
    return Response(status_code=HTTPStatus.NO_CONTENT)


@router.post(
    "/verify-email",
    status_code=HTTPStatus.NO_CONTENT,
    response_class=Response,
    summary="Verify email",
    operation_id="auth_verify_email",
    dependencies=[Depends(ip_rate_limit)],
    responses=error_responses(ErrorCode.TOKEN_INVALID, ErrorCode.RATE_LIMITED),
)
async def verify_email(body: VerifyEmailRequest, service: _AuthServiceDep) -> Response:
    await service.verify_email(body.token)
    return Response(status_code=HTTPStatus.NO_CONTENT)


@router.post(
    "/verify-email/resend",
    status_code=HTTPStatus.ACCEPTED,
    response_model=AcceptedResponse,
    summary="Resend the verification email",
    operation_id="auth_verify_email_resend",
    responses=error_responses(
        ErrorCode.UNAUTHENTICATED, ErrorCode.PASSWORD_CHANGE_REQUIRED, ErrorCode.RATE_LIMITED
    ),
)
async def resend_verification(
    principal: Annotated[Principal, Depends(get_gated_principal)], service: _AuthServiceDep
) -> AcceptedResponse:
    await service.resend_verification(principal.user_id)
    return _ACCEPTED


@router.post(
    "/setup",
    response_model=AuthResponse,
    summary="Complete trainer setup",
    operation_id="auth_setup",
    dependencies=[Depends(ip_rate_limit)],
    responses=error_responses(
        ErrorCode.TOKEN_INVALID, ErrorCode.WEAK_PASSWORD, ErrorCode.RATE_LIMITED
    ),
)
async def setup(
    body: SetupRequest, ctx: RequestContextDep, service: _AuthServiceDep
) -> AuthResponse:
    result = await service.setup(body.token, body.new_password, ctx)
    return to_auth_response(result.user, result.tokens)


@router.post(
    "/impersonation/exit",
    status_code=HTTPStatus.NO_CONTENT,
    response_class=Response,
    summary="End the impersonation session",
    operation_id="auth_impersonation_exit",
    responses=error_responses(
        ErrorCode.UNAUTHENTICATED, ErrorCode.FORBIDDEN, ErrorCode.IMPERSONATION_EXPIRED
    ),
)
async def exit_impersonation(
    principal: Annotated[Principal, Depends(get_principal)],  # ungated: exit must always work
    ctx: RequestContextDep,
    service: Annotated[ImpersonationService, Depends(get_impersonation_service)],
) -> Response:
    if principal.act is None:
        raise DomainError(ErrorCode.FORBIDDEN, "Not an impersonation session.")
    await service.exit(family_id=principal.family_id, ctx=ctx)
    return Response(status_code=HTTPStatus.NO_CONTENT)
