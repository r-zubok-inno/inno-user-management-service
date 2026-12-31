from http import HTTPStatus
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response

from src.api.deps import (
    Principal,
    RequestContextDep,
    get_auth_service,
    get_gated_principal,
    get_optional_principal,
    get_principal,
    get_request_metadata,
    ip_rate_limit,
    register_rate_limit,
    require_role,
)
from src.api.middleware import IMPERSONATED_BY_HEADER
from src.api.providers import (
    get_email_change_service,
    get_impersonation_service,
    get_registration_service,
)
from src.api.v1.auth.schemas import (
    AcceptedResponse,
    AuthResponse,
    EmailChangeConfirm,
    LoginRequest,
    LogoutRequest,
    PasswordResetConfirm,
    PasswordResetRequest,
    RefreshRequest,
    RegisterRequest,
    RegistrationResult,
    SetupRequest,
    SwitchContextRequest,
    TokenPair,
    VerifyEmailRequest,
    redeemable_profile_ids,
    to_auth_response,
    to_new_account,
    to_registration_result,
    to_token_pair,
)
from src.api.v1.common.responses import error_responses
from src.core.errors import DomainError, ErrorCode
from src.models.enums import Role
from src.services.auth import AuthService
from src.services.email_change import EmailChangeService
from src.services.impersonation import ImpersonationService
from src.services.registration import RegistrationService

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
    "/register",
    status_code=HTTPStatus.CREATED,
    response_model=AuthResponse | RegistrationResult,
    summary="Register or redeem a share link",
    operation_id="auth_register",
    description="Anonymous: creates an account (201). Signed in: adds the missing link (200).",
    dependencies=[Depends(register_rate_limit)],
    responses={
        HTTPStatus.OK.value: {"model": RegistrationResult},
        **error_responses(
            ErrorCode.UNAUTHENTICATED,
            ErrorCode.PASSWORD_CHANGE_REQUIRED,
            ErrorCode.CHILD_CANNOT_REDEEM,
            ErrorCode.EMAIL_NOT_VERIFIED,
            ErrorCode.LINK_EMAIL_MISMATCH,
            ErrorCode.NOT_FOUND,
            ErrorCode.SHARE_LINK_INVALID,
            ErrorCode.ACCOUNT_EXISTS,
            ErrorCode.WRONG_LINK_KIND,
            ErrorCode.COACH_ALREADY_ASSIGNED,
            ErrorCode.VALIDATION_ERROR,
            ErrorCode.WEAK_PASSWORD,
            ErrorCode.RATE_LIMITED,
            ErrorCode.NOT_AVAILABLE,
        ),
    },
)
async def register(
    response: Response,
    ctx: RequestContextDep,
    service: Annotated[RegistrationService, Depends(get_registration_service)],
    principal: Annotated[Principal | None, Depends(get_optional_principal)],
    body: RegisterRequest | None = None,
    share_code: str | None = None,
    camp_submission_id: UUID | None = None,
) -> AuthResponse | RegistrationResult:
    if camp_submission_id is not None:
        await service.register_from_camp(camp_submission_id)
    if share_code is None:
        raise DomainError(ErrorCode.VALIDATION_ERROR, "share_code is required.")
    if principal is None:
        result = await service.register(share_code, to_new_account(body), ctx)
        return to_auth_response(result.user, result.tokens)
    redemption = await service.redeem(
        share_code,
        user_id=principal.user_id,
        player_profile_ids=redeemable_profile_ids(body),
        ctx=ctx,
        act_user_id=principal.act,
    )
    response.status_code = HTTPStatus.OK
    return to_registration_result(redemption)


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
    body: RefreshRequest,
    request: Request,
    response: Response,
    ctx: RequestContextDep,
    service: _AuthServiceDep,
) -> TokenPair:
    tokens = await service.refresh(
        body.refresh_token, ctx, request_metadata=get_request_metadata(request)
    )
    if tokens.act_user_id is not None:
        response.headers[IMPERSONATED_BY_HEADER] = str(tokens.act_user_id)
    return to_token_pair(tokens)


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
    "/email-change/confirm",
    status_code=HTTPStatus.NO_CONTENT,
    response_class=Response,
    summary="Confirm an email change",
    operation_id="auth_email_change_confirm",
    dependencies=[Depends(ip_rate_limit)],
    responses=error_responses(
        ErrorCode.TOKEN_INVALID, ErrorCode.EMAIL_TAKEN, ErrorCode.RATE_LIMITED
    ),
)
async def confirm_email_change(
    body: EmailChangeConfirm,
    ctx: RequestContextDep,
    service: Annotated[EmailChangeService, Depends(get_email_change_service)],
) -> Response:
    await service.confirm(body.token, ctx)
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
