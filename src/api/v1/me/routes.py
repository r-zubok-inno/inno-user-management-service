from dataclasses import asdict
from http import HTTPStatus
from typing import Annotated

from fastapi import APIRouter, Depends, Response

from src.api.deps import (
    Principal,
    RequestContextDep,
    forbid_impersonation,
    get_auth_service,
    get_gated_principal,
    get_principal,
    get_profile_service,
    require_role,
)
from src.api.providers import (
    get_avatar_service,
    get_context_service,
    get_email_change_service,
)
from src.api.v1.auth.schemas import AcceptedResponse, to_user_brief
from src.api.v1.common.responses import error_responses
from src.api.v1.common.schemas import ConfirmUploadRequest, UploadUrlResponse
from src.api.v1.me.schemas import (
    ChangePasswordRequest,
    ContextItem,
    ContextsResponse,
    EmailChangeRequest,
    MeResponse,
    ProfileResponse,
    UpdateMe,
    UploadUrlRequest,
)
from src.core.errors import ErrorCode
from src.models.enums import Role
from src.models.identity import Profile, User
from src.services.auth import AuthService
from src.services.avatars import AvatarService
from src.services.contexts import ContextService
from src.services.email_change import EmailChangeService
from src.services.profile import ProfileService

router = APIRouter(prefix="/me", tags=["me"])

_ProfileServiceDep = Annotated[ProfileService, Depends(get_profile_service)]


@router.get(
    "",
    response_model=MeResponse,
    summary="Current user",
    operation_id="me_get",
    responses=error_responses(ErrorCode.UNAUTHENTICATED, ErrorCode.NOT_FOUND),
)
async def get_me(
    principal: Annotated[Principal, Depends(get_principal)], service: _ProfileServiceDep
) -> MeResponse:
    user, profile = await service.get_me(principal.user_id)
    return _to_me(user, profile, principal, service.avatar_url(profile))


@router.patch(
    "",
    response_model=MeResponse,
    summary="Update own profile",
    operation_id="me_update",
    responses=error_responses(
        ErrorCode.CHILD_FORBIDDEN,
        ErrorCode.UNAUTHENTICATED,
        ErrorCode.PASSWORD_CHANGE_REQUIRED,
        ErrorCode.NOT_FOUND,
        ErrorCode.VALIDATION_ERROR,
    ),
)
async def update_me(
    body: UpdateMe,
    principal: Annotated[Principal, Depends(get_gated_principal)],
    service: _ProfileServiceDep,
) -> MeResponse:
    user, profile = await service.update_me(principal.user_id, body.model_dump(exclude_unset=True))
    return _to_me(user, profile, principal, service.avatar_url(profile))


@router.get(
    "/contexts",
    response_model=ContextsResponse,
    summary="Trainer contexts the caller can switch to",
    operation_id="me_contexts",
    responses=error_responses(ErrorCode.UNAUTHENTICATED, ErrorCode.FORBIDDEN),
)
async def list_contexts(
    principal: Annotated[Principal, Depends(require_role(Role.PLAYER, Role.COACH))],
    service: Annotated[ContextService, Depends(get_context_service)],
) -> ContextsResponse:
    views = await service.list_contexts(
        user_id=principal.user_id, role=principal.role, current_trainer_id=principal.trainer_id
    )
    return ContextsResponse(items=[ContextItem(**asdict(view)) for view in views])


@router.post(
    "/password",
    status_code=HTTPStatus.NO_CONTENT,
    response_class=Response,
    summary="Change password",
    operation_id="me_change_password",
    responses=error_responses(
        ErrorCode.INVALID_CREDENTIALS, ErrorCode.WEAK_PASSWORD, ErrorCode.RATE_LIMITED
    ),
)
async def change_password(
    body: ChangePasswordRequest,
    principal: Annotated[Principal, Depends(get_principal)],
    service: Annotated[AuthService, Depends(get_auth_service)],
) -> Response:
    await service.change_password(
        user_id=principal.user_id,
        family_id=principal.family_id,
        current_password=body.current_password,
        new_password=body.new_password,
    )
    return Response(status_code=HTTPStatus.NO_CONTENT)


@router.post(
    "/email-change",
    status_code=HTTPStatus.ACCEPTED,
    response_model=AcceptedResponse,
    summary="Request an email change",
    operation_id="me_email_change",
    dependencies=[Depends(forbid_impersonation)],
    responses=error_responses(
        ErrorCode.UNAUTHENTICATED,
        ErrorCode.INVALID_CREDENTIALS,
        ErrorCode.PASSWORD_CHANGE_REQUIRED,
        ErrorCode.IMPERSONATION_FORBIDDEN,
        ErrorCode.CHILD_FORBIDDEN,
        ErrorCode.VALIDATION_ERROR,
        ErrorCode.RATE_LIMITED,
    ),
)
async def request_email_change(
    body: EmailChangeRequest,
    principal: Annotated[Principal, Depends(get_gated_principal)],
    ctx: RequestContextDep,
    service: Annotated[EmailChangeService, Depends(get_email_change_service)],
) -> AcceptedResponse:
    await service.request(
        user_id=principal.user_id,
        new_email=str(body.new_email),
        current_password=body.current_password,
        ctx=ctx,
    )
    return AcceptedResponse()


@router.post(
    "/avatar/upload-url",
    response_model=UploadUrlResponse,
    summary="Get a presigned avatar upload URL",
    operation_id="me_avatar_upload_url",
    responses=error_responses(
        ErrorCode.UNAUTHENTICATED,
        ErrorCode.PASSWORD_CHANGE_REQUIRED,
        ErrorCode.VALIDATION_ERROR,
        ErrorCode.NOT_AVAILABLE,
    ),
)
async def avatar_upload_url(
    body: UploadUrlRequest,
    principal: Annotated[Principal, Depends(get_gated_principal)],
    service: Annotated[AvatarService, Depends(get_avatar_service)],
) -> UploadUrlResponse:
    upload = await service.upload_url(principal.user_id, body.content_type, body.size_bytes)
    return UploadUrlResponse(
        upload_url=upload.presigned.url,
        object_key=upload.object_key,
        required_headers=dict(upload.presigned.headers),
        expires_at=upload.presigned.expires_at,
    )


@router.post(
    "/avatar/confirm",
    response_model=ProfileResponse,
    summary="Validate and save an uploaded avatar",
    operation_id="me_avatar_confirm",
    responses=error_responses(
        ErrorCode.UNAUTHENTICATED,
        ErrorCode.PASSWORD_CHANGE_REQUIRED,
        ErrorCode.NOT_FOUND,
        ErrorCode.INVALID_STATE_TRANSITION,
        ErrorCode.VALIDATION_ERROR,
        ErrorCode.UPLOAD_REJECTED,
        ErrorCode.NOT_AVAILABLE,
    ),
)
async def avatar_confirm(
    body: ConfirmUploadRequest,
    principal: Annotated[Principal, Depends(get_gated_principal)],
    service: Annotated[AvatarService, Depends(get_avatar_service)],
    profiles: _ProfileServiceDep,
) -> ProfileResponse:
    profile = await service.confirm(principal.user_id, body.object_key)
    return _to_profile(profile, profiles.avatar_url(profile))


def _to_me(
    user: User, profile: Profile, principal: Principal, avatar_url: str | None
) -> MeResponse:
    return MeResponse(
        user=to_user_brief(user),
        profile=_to_profile(profile, avatar_url),
        trainer_id=principal.trainer_id,
        impersonated_by=principal.act,
    )


def _to_profile(profile: Profile, avatar_url: str | None) -> ProfileResponse:
    return ProfileResponse(
        first_name=profile.first_name,
        last_name=profile.last_name,
        phone=profile.phone,
        school=profile.school,
        timezone=profile.timezone,
        avatar_url=avatar_url,
    )
