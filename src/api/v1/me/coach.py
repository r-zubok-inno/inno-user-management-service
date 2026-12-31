from typing import Annotated

from fastapi import APIRouter, Depends

from src.api.deps import Principal, require_role
from src.api.providers import get_coach_service
from src.api.v1.common.responses import error_responses
from src.api.v1.me.coach_schemas import CoachProfileResponse, UpdateCoachProfile
from src.core.errors import ErrorCode
from src.models.enums import Role
from src.services.coaches import CoachService

router = APIRouter(prefix="/me/coach-profile", tags=["me"])

_CoachDep = Annotated[Principal, Depends(require_role(Role.COACH))]
_ServiceDep = Annotated[CoachService, Depends(get_coach_service)]


@router.get(
    "",
    response_model=CoachProfileResponse,
    summary="My coach profile",
    operation_id="me_coach_profile_get",
    responses=error_responses(ErrorCode.UNAUTHENTICATED, ErrorCode.FORBIDDEN, ErrorCode.NOT_FOUND),
)
async def get_coach_profile(principal: _CoachDep, service: _ServiceDep) -> CoachProfileResponse:
    return CoachProfileResponse.model_validate(await service.get_own(principal.user_id))


@router.patch(
    "",
    response_model=CoachProfileResponse,
    summary="Update my coach profile",
    operation_id="me_coach_profile_update",
    responses=error_responses(
        ErrorCode.UNAUTHENTICATED,
        ErrorCode.FORBIDDEN,
        ErrorCode.NOT_FOUND,
        ErrorCode.VALIDATION_ERROR,
    ),
)
async def update_coach_profile(
    body: UpdateCoachProfile, principal: _CoachDep, service: _ServiceDep
) -> CoachProfileResponse:
    coach = await service.update_own(principal.user_id, body.model_dump(exclude_unset=True))
    return CoachProfileResponse.model_validate(coach)
