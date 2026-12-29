from http import HTTPStatus
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query

from src.api.deps import Principal, RequestContextDep, require_admin
from src.api.hidden import HiddenRoute
from src.api.providers import (
    get_admin_service,
    get_availability_service,
    get_impersonation_service,
)
from src.api.v1.admin.schemas import (
    AdminUpdateUser,
    AdminUserDetail,
    AdminUserSummary,
    EraseRequest,
    ErasureResponse,
    ImpersonateRequest,
    ImpersonationResponse,
    ProvisionTrainer,
    ProvisionTrainerResponse,
    StatusChangeRequest,
    to_detail,
    to_impersonation_response,
    to_summary,
)
from src.api.v1.auth.schemas import AcceptedResponse
from src.api.v1.common.availability import AvailabilityResponse, to_availability_response
from src.api.v1.common.pagination import PageDep
from src.api.v1.common.responses import error_responses
from src.api.v1.common.schemas import CursorPage, NoNulStr, Role, UserStatus
from src.core.errors import ErrorCode
from src.repositories.admin import UserFilter
from src.services.admin import AdminService, NewTrainer
from src.services.availability import AvailabilityService
from src.services.impersonation import ImpersonationService

router = APIRouter(prefix="/admin", tags=["admin"])
_hidden = APIRouter(route_class=HiddenRoute)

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
    query: Annotated[NoNulStr | None, Query(min_length=2, max_length=100)] = None,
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


@_hidden.get(
    "/users/{user_id}/availability",
    response_model=AvailabilityResponse,
    summary="Availability of a coach",
    operation_id="admin_coach_availability",
    responses=error_responses(ErrorCode.NOT_FOUND),
)
async def coach_availability(
    user_id: UUID,
    _: _AdminDep,
    service: Annotated[AvailabilityService, Depends(get_availability_service)],
) -> AvailabilityResponse:
    return to_availability_response(await service.get_coach_week(user_id))


router.include_router(_hidden)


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


@router.post(
    "/users/trainers",
    status_code=HTTPStatus.CREATED,
    response_model=ProvisionTrainerResponse,
    summary="Provision a trainer",
    operation_id="admin_provision_trainer",
    responses=error_responses(
        *_COMMON_ERRORS, ErrorCode.EMAIL_TAKEN, ErrorCode.SLUG_TAKEN, ErrorCode.VALIDATION_ERROR
    ),
)
async def provision_trainer(
    body: ProvisionTrainer, admin: _AdminDep, ctx: RequestContextDep, service: _AdminServiceDep
) -> ProvisionTrainerResponse:
    user, trainer = await service.provision_trainer(
        admin_id=admin.user_id,
        data=NewTrainer(**body.model_dump(mode="json")),  # JSON mode: website as str
        ctx=ctx,
    )
    return ProvisionTrainerResponse(
        id=user.id, email=user.email, business_name=trainer.business_name, slug=trainer.slug
    )


@router.post(
    "/users/{user_id}/resend-invite",
    status_code=HTTPStatus.ACCEPTED,
    response_model=AcceptedResponse,
    summary="Re-send the trainer invite",
    operation_id="admin_resend_invite",
    responses=error_responses(
        *_COMMON_ERRORS,
        ErrorCode.NOT_FOUND,
        ErrorCode.INVALID_STATE_TRANSITION,
        ErrorCode.RATE_LIMITED,
    ),
)
async def resend_invite(
    user_id: UUID, admin: _AdminDep, ctx: RequestContextDep, service: _AdminServiceDep
) -> AcceptedResponse:
    await service.resend_invite(admin_id=admin.user_id, user_id=user_id, ctx=ctx)
    return AcceptedResponse()


@router.post(
    "/users/{user_id}/deactivate",
    response_model=AdminUserDetail,
    summary="Deactivate a user",
    operation_id="admin_deactivate_user",
    responses=error_responses(
        *_COMMON_ERRORS,
        ErrorCode.FORBIDDEN,
        ErrorCode.IMPERSONATION_FORBIDDEN,
        ErrorCode.NOT_FOUND,
        ErrorCode.USER_ERASED,
        ErrorCode.INVALID_STATE_TRANSITION,
    ),
)
async def deactivate_user(
    user_id: UUID,
    admin: _AdminDep,
    ctx: RequestContextDep,
    service: _AdminServiceDep,
    body: StatusChangeRequest | None = None,
) -> AdminUserDetail:
    view = await service.deactivate(
        admin_id=admin.user_id, user_id=user_id, reason=body.reason if body else None, ctx=ctx
    )
    return to_detail(view)


@router.post(
    "/users/{user_id}/reactivate",
    response_model=AdminUserDetail,
    summary="Reactivate a user",
    operation_id="admin_reactivate_user",
    responses=error_responses(
        *_COMMON_ERRORS,
        ErrorCode.FORBIDDEN,
        ErrorCode.IMPERSONATION_FORBIDDEN,
        ErrorCode.NOT_FOUND,
        ErrorCode.USER_ERASED,
        ErrorCode.INVALID_STATE_TRANSITION,
    ),
)
async def reactivate_user(
    user_id: UUID,
    admin: _AdminDep,
    ctx: RequestContextDep,
    service: _AdminServiceDep,
    body: StatusChangeRequest | None = None,
) -> AdminUserDetail:
    view = await service.reactivate(
        admin_id=admin.user_id, user_id=user_id, reason=body.reason if body else None, ctx=ctx
    )
    return to_detail(view)


@router.delete(
    "/users/{user_id}",
    response_model=ErasureResponse,
    summary="Erase a user (GDPR)",
    operation_id="admin_erase_user",
    responses=error_responses(
        *_COMMON_ERRORS,
        ErrorCode.NOT_FOUND,
        ErrorCode.ALREADY_ERASED,
        ErrorCode.TENANT_NOT_EMPTY,
        ErrorCode.CHILD_LOGIN_ERASURE_UNSUPPORTED,
    ),
)
async def erase_user(
    user_id: UUID,
    admin: _AdminDep,
    ctx: RequestContextDep,
    service: _AdminServiceDep,
    body: EraseRequest | None = None,
    reason: Annotated[NoNulStr | None, Query(max_length=500)] = None,
) -> ErasureResponse:
    result = await service.erase(
        admin_id=admin.user_id,
        user_id=user_id,
        reason=(body.reason if body and body.reason else reason),
        ctx=ctx,
    )
    return ErasureResponse(
        user_id=result.user_id,
        erased_at=result.erased_at,
        legal_retention_until=result.legal_retention_until,
        erased_dependent_count=result.erased_dependent_count,
    )
