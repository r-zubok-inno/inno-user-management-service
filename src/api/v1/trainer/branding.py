from typing import Annotated

from fastapi import APIRouter, Depends

from src.api.deps import Principal, TenantScope, require_role, require_tenant_scope
from src.api.providers import get_branding_service
from src.api.v1.common.responses import error_responses
from src.api.v1.common.schemas import ConfirmUploadRequest, UploadUrlResponse
from src.api.v1.trainer.branding_schemas import (
    BrandingResponse,
    LogoUploadRequest,
    UpdateBranding,
)
from src.core.errors import ErrorCode
from src.models.enums import Role
from src.services.branding import BrandingService

# Mounted under the trainer router, which adds the role and tenant guards.
router = APIRouter(prefix="/branding")

_PrincipalDep = Annotated[Principal, Depends(require_role(Role.TRAINER))]
_ScopeDep = Annotated[TenantScope, Depends(require_tenant_scope)]
_ServiceDep = Annotated[BrandingService, Depends(get_branding_service)]
_COMMON = (
    ErrorCode.UNAUTHENTICATED,
    ErrorCode.FORBIDDEN,
    ErrorCode.PASSWORD_CHANGE_REQUIRED,
)


@router.get(
    "",
    response_model=BrandingResponse,
    summary="My branding",
    operation_id="trainer_branding",
    responses=error_responses(*_COMMON, ErrorCode.NOT_FOUND),
)
async def get_branding(scope: _ScopeDep, service: _ServiceDep) -> BrandingResponse:
    return BrandingResponse.model_validate(await service.get(scope.trainer_id))


@router.patch(
    "",
    response_model=BrandingResponse,
    summary="Change my branding",
    operation_id="trainer_update_branding",
    responses=error_responses(*_COMMON, ErrorCode.NOT_FOUND, ErrorCode.VALIDATION_ERROR),
)
async def update_branding(
    body: UpdateBranding, principal: _PrincipalDep, scope: _ScopeDep, service: _ServiceDep
) -> BrandingResponse:
    changes = body.model_dump(exclude_unset=True, mode="json")  # AnyHttpUrl becomes str
    view = await service.update(scope.trainer_id, changes, act_user_id=principal.act)
    return BrandingResponse.model_validate(view)


@router.post(
    "/logo/upload-url",
    response_model=UploadUrlResponse,
    summary="Get a presigned logo upload URL",
    operation_id="trainer_logo_upload_url",
    responses=error_responses(*_COMMON, ErrorCode.VALIDATION_ERROR, ErrorCode.NOT_AVAILABLE),
)
async def logo_upload_url(
    body: LogoUploadRequest, scope: _ScopeDep, service: _ServiceDep
) -> UploadUrlResponse:
    upload = await service.start_logo_upload(scope.trainer_id, body.content_type, body.size_bytes)
    return UploadUrlResponse(
        upload_url=upload.presigned.url,
        object_key=upload.object_key,
        required_headers=dict(upload.presigned.headers),
        expires_at=upload.presigned.expires_at,
    )


@router.post(
    "/logo/confirm",
    response_model=BrandingResponse,
    summary="Validate and publish an uploaded logo",
    operation_id="trainer_logo_confirm",
    responses=error_responses(
        *_COMMON,
        ErrorCode.NOT_FOUND,
        ErrorCode.INVALID_STATE_TRANSITION,
        ErrorCode.VALIDATION_ERROR,
        ErrorCode.UPLOAD_REJECTED,
        ErrorCode.NOT_AVAILABLE,
    ),
)
async def logo_confirm(
    body: ConfirmUploadRequest,
    principal: _PrincipalDep,
    scope: _ScopeDep,
    service: _ServiceDep,
) -> BrandingResponse:
    view = await service.confirm_logo(scope.trainer_id, body.object_key, act_user_id=principal.act)
    return BrandingResponse.model_validate(view)
