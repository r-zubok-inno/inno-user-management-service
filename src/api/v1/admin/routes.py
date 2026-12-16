from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends

from src.api.deps import Principal, RequestContextDep, require_admin
from src.api.providers import get_impersonation_service
from src.api.v1.admin.schemas import (
    ImpersonateRequest,
    ImpersonationResponse,
    to_impersonation_response,
)
from src.api.v1.common.responses import error_responses
from src.core.errors import ErrorCode
from src.services.impersonation import ImpersonationService

router = APIRouter(prefix="/admin", tags=["admin"])

_AdminDep = Annotated[Principal, Depends(require_admin)]


@router.post(
    "/users/{user_id}/impersonate",
    response_model=ImpersonationResponse,
    summary="Start an impersonation session",
    operation_id="admin_impersonate_user",
    responses=error_responses(
        ErrorCode.UNAUTHENTICATED,
        ErrorCode.FORBIDDEN,
        ErrorCode.IMPERSONATION_FORBIDDEN,
        ErrorCode.CANNOT_IMPERSONATE_ADMIN,
        ErrorCode.NOT_FOUND,
        ErrorCode.TARGET_NOT_ACTIVE,
        ErrorCode.VALIDATION_ERROR,
    ),
)
async def impersonate_user(
    user_id: UUID,
    body: ImpersonateRequest,
    admin: _AdminDep,
    ctx: RequestContextDep,
    service: Annotated[ImpersonationService, Depends(get_impersonation_service)],
) -> ImpersonationResponse:
    started = await service.start(
        admin_id=admin.user_id, target_id=user_id, reason=body.reason, ctx=ctx
    )
    return to_impersonation_response(started)
