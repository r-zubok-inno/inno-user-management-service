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
from src.api.hidden import HiddenRoute
from src.api.providers import (
    get_availability_service,
    get_event_service,
    get_trainer_players_service,
)
from src.api.v1.common.availability import AvailabilityResponse, to_availability_response
from src.api.v1.common.responses import error_responses
from src.api.v1.events.schemas import CreateEvent, EventResponse
from src.api.v1.trainer.branding import router as branding_router
from src.api.v1.trainer.coaches import router as coaches_router
from src.api.v1.trainer.share_links import router as share_links_router
from src.core.errors import ErrorCode
from src.models.enums import Role
from src.services.availability import AvailabilityService
from src.services.events import EventService, NewEvent
from src.services.trainer_players import TrainerPlayersService

# Router-level dependencies make every route here trainer-only and tenant-scoped.
router = APIRouter(
    prefix="/trainer",
    tags=["trainer"],
    dependencies=[Depends(require_role(Role.TRAINER)), Depends(require_tenant_scope)],
)
_hidden = APIRouter(route_class=HiddenRoute)  # 01.10#1

router.include_router(share_links_router)  # inherits the guards above
router.include_router(coaches_router)
router.include_router(branding_router)

_ScopeDep = Annotated[TenantScope, Depends(require_tenant_scope)]
_AvailabilityDep = Annotated[AvailabilityService, Depends(get_availability_service)]
_READ_ERRORS = error_responses(ErrorCode.UNAUTHENTICATED, ErrorCode.FORBIDDEN, ErrorCode.NOT_FOUND)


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


@router.get(
    "/players/{player_id}/availability",
    response_model=AvailabilityResponse,
    summary="Availability of a linked player",
    operation_id="trainer_player_availability",
    responses=_READ_ERRORS,
)
async def player_availability(
    player_id: UUID, scope: _ScopeDep, service: _AvailabilityDep
) -> AvailabilityResponse:
    return to_availability_response(
        await service.get_for_trainer_player(scope.trainer_id, player_id)
    )


@_hidden.get(
    "/coaches/{coach_id}/availability",
    response_model=AvailabilityResponse,
    summary="Availability of one of my coaches",
    operation_id="trainer_coach_availability",
    responses=error_responses(ErrorCode.NOT_FOUND),
)
async def coach_availability(
    coach_id: UUID, scope: _ScopeDep, service: _AvailabilityDep
) -> AvailabilityResponse:
    return to_availability_response(await service.get_for_trainer_coach(scope.trainer_id, coach_id))


router.include_router(_hidden)  # after the route; inherits the trainer guards


@router.post(
    "/events",
    response_model=EventResponse,
    status_code=HTTPStatus.CREATED,
    summary="Create an event",
    operation_id="trainer_create_event",
    responses=error_responses(
        ErrorCode.UNAUTHENTICATED,
        ErrorCode.FORBIDDEN,
        ErrorCode.NOT_FOUND,
        ErrorCode.VALIDATION_ERROR,
    ),
)
async def create_event(
    body: CreateEvent,
    principal: Annotated[Principal, Depends(require_role(Role.TRAINER))],
    scope: _ScopeDep,
    ctx: RequestContextDep,
    service: Annotated[EventService, Depends(get_event_service)],
) -> EventResponse:
    event = await service.create(
        scope.trainer_id, NewEvent(**body.model_dump()), act_user_id=principal.act, ctx=ctx
    )
    return EventResponse.model_validate(event)
