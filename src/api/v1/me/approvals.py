from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header

from src.api.deps import Principal, RequestContextDep, require_parent
from src.api.providers import get_approval_service
from src.api.v1.common.pagination import PageDep
from src.api.v1.common.responses import error_responses
from src.api.v1.common.schemas import CursorPage
from src.api.v1.me.approval_schemas import ApprovalResponse, DenyApprovalRequest
from src.core.errors import ErrorCode
from src.models.enums import ApprovalStatus
from src.services.approvals import ApprovalService

router = APIRouter(prefix="/me/approvals", tags=["approvals"])

_ParentDep = Annotated[Principal, Depends(require_parent)]
_ServiceDep = Annotated[ApprovalService, Depends(get_approval_service)]
_IdempotencyKey = Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=200)]
_DECISION_ERRORS = error_responses(
    ErrorCode.UNAUTHENTICATED,
    ErrorCode.FORBIDDEN,
    ErrorCode.CHILD_FORBIDDEN,
    ErrorCode.EMAIL_NOT_VERIFIED,
    ErrorCode.PASSWORD_CHANGE_REQUIRED,
    ErrorCode.NOT_FOUND,
    ErrorCode.APPROVAL_NOT_PENDING,
    ErrorCode.INVALID_STATE_TRANSITION,
    ErrorCode.IDEMPOTENCY_KEY_REUSED,
    ErrorCode.VALIDATION_ERROR,
    ErrorCode.NOT_AVAILABLE,
)


@router.get(
    "",
    response_model=CursorPage[ApprovalResponse],
    summary="Purchases waiting for me",
    operation_id="approvals_list",
    responses=error_responses(
        ErrorCode.UNAUTHENTICATED,
        ErrorCode.FORBIDDEN,
        ErrorCode.CHILD_FORBIDDEN,
        ErrorCode.PASSWORD_CHANGE_REQUIRED,
        ErrorCode.VALIDATION_ERROR,
    ),
)
async def list_approvals(
    principal: _ParentDep,
    service: _ServiceDep,
    page: PageDep,
    status: ApprovalStatus = ApprovalStatus.PENDING,
) -> CursorPage[ApprovalResponse]:
    views, next_cursor = await service.list_approvals(principal.user_id, status, page)
    return CursorPage(
        items=[ApprovalResponse.model_validate(view) for view in views], next_cursor=next_cursor
    )


@router.post(
    "/{approval_id}/approve",
    response_model=ApprovalResponse,
    summary="Approve a purchase",
    operation_id="approvals_approve",
    responses=_DECISION_ERRORS,
)
async def approve(
    approval_id: UUID,
    idempotency_key: _IdempotencyKey,
    principal: _ParentDep,
    ctx: RequestContextDep,
    service: _ServiceDep,
) -> ApprovalResponse:
    view = await service.approve(
        principal.user_id,
        approval_id,
        idempotency_key=idempotency_key,
        act_user_id=principal.act,
        ctx=ctx,
    )
    return ApprovalResponse.model_validate(view)


@router.post(
    "/{approval_id}/deny",
    response_model=ApprovalResponse,
    summary="Deny a purchase",
    operation_id="approvals_deny",
    responses=_DECISION_ERRORS,
)
async def deny(
    approval_id: UUID,
    body: DenyApprovalRequest,
    idempotency_key: _IdempotencyKey,
    principal: _ParentDep,
    ctx: RequestContextDep,
    service: _ServiceDep,
) -> ApprovalResponse:
    view = await service.deny(
        principal.user_id,
        approval_id,
        parent_note=body.parent_note,
        idempotency_key=idempotency_key,
        act_user_id=principal.act,
        ctx=ctx,
    )
    return ApprovalResponse.model_validate(view)
