from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends

from src.api.deps import Principal, require_role
from src.api.providers import get_availability_service
from src.api.v1.common.availability import (
    AvailabilityResponse,
    ReplaceAvailabilityRequest,
    to_availability_response,
)
from src.api.v1.common.responses import error_responses
from src.core.errors import ErrorCode
from src.models.enums import Role
from src.services.availability import AvailabilityService

router = APIRouter(tags=["availability"])

_OwnerDep = Annotated[Principal, Depends(require_role(Role.PLAYER, Role.COACH))]
_ParentDep = Annotated[Principal, Depends(require_role(Role.PLAYER))]
_ServiceDep = Annotated[AvailabilityService, Depends(get_availability_service)]
_READ_CODES = (
    ErrorCode.UNAUTHENTICATED,
    ErrorCode.FORBIDDEN,
    ErrorCode.NOT_FOUND,
    ErrorCode.VALIDATION_ERROR,
)
_READ_ERRORS = error_responses(*_READ_CODES)
_WRITE_ERRORS = error_responses(*_READ_CODES, ErrorCode.OVERLAPPING_WINDOWS)


@router.get(
    "/me/availability",
    response_model=AvailabilityResponse,
    operation_id="availability_get_own",
    responses=_READ_ERRORS,
)
async def get_own(principal: _OwnerDep, service: _ServiceDep) -> AvailabilityResponse:
    return to_availability_response(await service.get_own(principal.user_id, principal.role))


@router.put(
    "/me/availability",
    response_model=AvailabilityResponse,
    operation_id="availability_replace_own",
    responses=_WRITE_ERRORS,
)
async def replace_own(
    body: ReplaceAvailabilityRequest, principal: _OwnerDep, service: _ServiceDep
) -> AvailabilityResponse:
    week = await service.replace_own(principal.user_id, principal.role, body.to_windows())
    return to_availability_response(week)


@router.get(
    "/me/players/{player_id}/availability",
    response_model=AvailabilityResponse,
    operation_id="availability_get_dependent",
    responses=_READ_ERRORS,
)
async def get_dependent(
    player_id: UUID, principal: _ParentDep, service: _ServiceDep
) -> AvailabilityResponse:
    return to_availability_response(await service.get_dependent(principal.user_id, player_id))


@router.put(
    "/me/players/{player_id}/availability",
    response_model=AvailabilityResponse,
    operation_id="availability_replace_dependent",
    responses=_WRITE_ERRORS,
)
async def replace_dependent(
    player_id: UUID, body: ReplaceAvailabilityRequest, principal: _ParentDep, service: _ServiceDep
) -> AvailabilityResponse:
    week = await service.replace_dependent(principal.user_id, player_id, body.to_windows())
    return to_availability_response(week)
