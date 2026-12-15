from http import HTTPStatus
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Response

from src.api.deps import (
    Principal,
    RequestContextDep,
    TenantScope,
    require_role,
    require_tenant_scope,
)
from src.api.providers import get_trainer_players_service
from src.api.v1.common.responses import error_responses
from src.core.errors import ErrorCode
from src.models.enums import Role
from src.services.trainer_players import TrainerPlayersService

router = APIRouter(prefix="/trainer", tags=["trainer"])


@router.delete(
    "/players/{player_id}",
    status_code=HTTPStatus.NO_CONTENT,
    response_class=Response,
    summary="End the trainer's link with a player",
    operation_id="trainer_end_player_link",
    responses=error_responses(
        ErrorCode.UNAUTHENTICATED,
        ErrorCode.FORBIDDEN,
        ErrorCode.NOT_FOUND,
        ErrorCode.ACTIVE_COMMITMENTS,
        ErrorCode.NOT_AVAILABLE,
    ),
)
async def end_player_link(
    player_id: UUID,
    principal: Annotated[Principal, Depends(require_role(Role.TRAINER))],
    scope: Annotated[TenantScope, Depends(require_tenant_scope)],
    ctx: RequestContextDep,
    service: Annotated[TrainerPlayersService, Depends(get_trainer_players_service)],
) -> Response:
    await service.end_link(
        trainer_id=scope.trainer_id,
        player_profile_id=player_id,
        act_user_id=principal.act,
        ctx=ctx,
    )
    return Response(status_code=HTTPStatus.NO_CONTENT)
