"""Included by `trainer/routes.py`, whose router makes every route trainer-only and scoped."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends

from src.api.deps import (
    Principal,
    RequestContextDep,
    TenantScope,
    require_role,
    require_tenant_scope,
)
from src.api.providers import get_coach_service
from src.api.v1.common.pagination import PageDep
from src.api.v1.common.responses import error_responses
from src.api.v1.common.schemas import CursorPage
from src.api.v1.trainer.coach_schemas import CoachSummary, to_coach_summary
from src.core.errors import ErrorCode
from src.models.enums import Role
from src.services.coaches import CoachService

router = APIRouter(prefix="/coaches")

_ScopeDep = Annotated[TenantScope, Depends(require_tenant_scope)]
_ServiceDep = Annotated[CoachService, Depends(get_coach_service)]


@router.get(
    "",
    response_model=CursorPage[CoachSummary],
    summary="List my coaches",
    operation_id="trainer_list_coaches",
    responses=error_responses(
        ErrorCode.UNAUTHENTICATED, ErrorCode.FORBIDDEN, ErrorCode.VALIDATION_ERROR
    ),
)
async def list_coaches(
    scope: _ScopeDep, service: _ServiceDep, page: PageDep, is_active: bool | None = None
) -> CursorPage[CoachSummary]:
    rows, next_cursor = await service.list_for_trainer(scope.trainer_id, page, is_active=is_active)
    return CursorPage(items=[to_coach_summary(row) for row in rows], next_cursor=next_cursor)


@router.post(
    "/{coach_id}/deactivate",
    response_model=CoachSummary,
    summary="Deactivate one of my coaches",
    operation_id="trainer_deactivate_coach",
    responses=error_responses(
        ErrorCode.UNAUTHENTICATED,
        ErrorCode.FORBIDDEN,
        ErrorCode.NOT_FOUND,
        ErrorCode.INVALID_STATE_TRANSITION,
    ),
)
async def deactivate_coach(
    coach_id: UUID,
    principal: Annotated[Principal, Depends(require_role(Role.TRAINER))],
    scope: _ScopeDep,
    ctx: RequestContextDep,
    service: _ServiceDep,
) -> CoachSummary:
    row = await service.deactivate(
        trainer_id=scope.trainer_id, coach_id=coach_id, act_user_id=principal.act, ctx=ctx
    )
    return to_coach_summary(row)
