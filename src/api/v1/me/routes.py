from http import HTTPStatus
from typing import Annotated

from fastapi import APIRouter, Depends, Response

from src.api.deps import (
    Principal,
    get_auth_service,
    get_gated_principal,
    get_principal,
    get_profile_service,
)
from src.api.v1.auth.schemas import to_user_brief
from src.api.v1.common.responses import error_responses
from src.api.v1.me.schemas import ChangePasswordRequest, MeResponse, ProfileResponse, UpdateMe
from src.core.errors import ErrorCode
from src.models.identity import Profile, User
from src.services.auth import AuthService
from src.services.profile import ProfileService

router = APIRouter(prefix="/me", tags=["me"])

_ProfileServiceDep = Annotated[ProfileService, Depends(get_profile_service)]


@router.get(
    "",
    response_model=MeResponse,
    summary="Current user",
    operation_id="me_get",
    responses=error_responses(ErrorCode.UNAUTHENTICATED),
)
async def get_me(
    principal: Annotated[Principal, Depends(get_principal)], service: _ProfileServiceDep
) -> MeResponse:
    user, profile = await service.get_me(principal.user_id)
    return _to_me(user, profile, principal)


@router.patch(
    "",
    response_model=MeResponse,
    summary="Update own profile",
    operation_id="me_update",
    responses=error_responses(
        ErrorCode.UNAUTHENTICATED, ErrorCode.PASSWORD_CHANGE_REQUIRED, ErrorCode.VALIDATION_ERROR
    ),
)
async def update_me(
    body: UpdateMe,
    principal: Annotated[Principal, Depends(get_gated_principal)],
    service: _ProfileServiceDep,
) -> MeResponse:
    user, profile = await service.update_me(principal.user_id, body.model_dump(exclude_unset=True))
    return _to_me(user, profile, principal)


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


def _to_me(user: User, profile: Profile, principal: Principal) -> MeResponse:
    return MeResponse(
        user=to_user_brief(user),
        profile=ProfileResponse(
            first_name=profile.first_name,
            last_name=profile.last_name,
            phone=profile.phone,
            school=profile.school,
            timezone=profile.timezone,
            avatar_url=None,
        ),
        trainer_id=principal.trainer_id,
        impersonated_by=principal.act,
    )
