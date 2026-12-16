from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query

from src.api.deps import Principal, RequestContextDep, require_admin
from src.api.providers import get_admin_service, get_impersonation_service
from src.api.v1.admin.schemas import (
    AdminUpdateUser,
    AdminUserDetail,
    AdminUserSummary,
    ImpersonateRequest,
    ImpersonationResponse,
    to_detail,
    to_impersonation_response,
    to_summary,
)
from src.api.v1.common.pagination import PageDep
from src.api.v1.common.responses import error_responses
from src.api.v1.common.schemas import CursorPage, Role, UserStatus
from src.core.errors import ErrorCode
from src.repositories.admin import UserFilter
from src.services.admin import AdminService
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


_AdminServiceDep = Annotated[AdminService, Depends(get_admin_service)]
_COMMON_ERRORS = (ErrorCode.UNAUTHENTICATED, ErrorCode.FORBIDDEN, ErrorCode.IMPERSONATION_FORBIDDEN)


@router.get(
    "/users",
    response_model=CursorPage[AdminUserSummary],
    summary="List users",
    operation_id="admin_list_users",
    responses=error_responses(*_COMMON_ERRORS, ErrorCode.VALIDATION_ERROR),
)
async def list_users(
    _: _AdminDep,
    service: _AdminServiceDep,
    page: PageDep,
    role: Role | None = None,
    status: UserStatus | None = None,
    trainer_id: UUID | None = None,
    query: Annotated[str | None, Query(min_length=2, max_length=100)] = None,
) -> CursorPage[AdminUserSummary]:
    rows, next_cursor = await service.list_users(
        UserFilter(role=role, status=status, trainer_id=trainer_id, query=query), page
    )
    return CursorPage(
        items=[to_summary(user, profile) for user, profile in rows], next_cursor=next_cursor
    )


@router.get(
    "/users/{user_id}",
    response_model=AdminUserDetail,
    summary="Get a user",
    operation_id="admin_get_user",
    responses=error_responses(*_COMMON_ERRORS, ErrorCode.NOT_FOUND),
)
async def get_user(user_id: UUID, _: _AdminDep, service: _AdminServiceDep) -> AdminUserDetail:
    return to_detail(await service.get_user(user_id))


@router.patch(
    "/users/{user_id}",
    response_model=AdminUserDetail,
    summary="Edit a user",
    operation_id="admin_update_user",
    responses=error_responses(
        *_COMMON_ERRORS, ErrorCode.NOT_FOUND, ErrorCode.USER_ERASED, ErrorCode.VALIDATION_ERROR
    ),
)
async def update_user(
    user_id: UUID,
    body: AdminUpdateUser,
    admin: _AdminDep,
    ctx: RequestContextDep,
    service: _AdminServiceDep,
) -> AdminUserDetail:
    view = await service.update_user(
        admin_id=admin.user_id,
        user_id=user_id,
        changes=body.model_dump(exclude_unset=True),
        ctx=ctx,
    )
    return to_detail(view)
