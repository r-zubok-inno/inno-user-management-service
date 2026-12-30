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
from src.api.providers import get_event_service, get_rsvp_service
from src.api.v1.common.pagination import PageDep
from src.api.v1.common.responses import error_responses
from src.api.v1.common.schemas import CursorPage
from src.api.v1.events.schemas import EventResponse, RsvpConfirmed, RsvpPending
from src.core.errors import ErrorCode
from src.models.enums import Role
from src.services.events import EventService
from src.services.rsvps import RsvpService

router = APIRouter(
    prefix="/events",
    tags=["events"],
    dependencies=[Depends(require_role(Role.PLAYER)), Depends(require_tenant_scope)],
)


@router.get(
    "",
    response_model=CursorPage[EventResponse],
    summary="Upcoming events of the current trainer",
    operation_id="events_list",
    responses=error_responses(
        ErrorCode.UNAUTHENTICATED, ErrorCode.FORBIDDEN, ErrorCode.VALIDATION_ERROR
    ),
)
async def list_events(
    page: PageDep,
    scope: Annotated[TenantScope, Depends(require_tenant_scope)],
    service: Annotated[EventService, Depends(get_event_service)],
) -> CursorPage[EventResponse]:
    events, next_cursor = await service.list_upcoming(scope.trainer_id, page)
    return CursorPage(
        items=[EventResponse.model_validate(event) for event in events], next_cursor=next_cursor
    )


@router.post(
    "/{event_id}/rsvp",
    response_model=RsvpPending | RsvpConfirmed,
    status_code=HTTPStatus.CREATED,
    summary="Book a paid seat; a child's request waits for the parent",
    operation_id="events_rsvp",
    responses={
        HTTPStatus.ACCEPTED.value: {"model": RsvpPending},
        **error_responses(
            ErrorCode.UNAUTHENTICATED,
            ErrorCode.FORBIDDEN,
            ErrorCode.NOT_FOUND,
            ErrorCode.INVALID_STATE_TRANSITION,
            ErrorCode.EMAIL_NOT_VERIFIED,
            ErrorCode.NOT_AVAILABLE,
        ),
    },
)
async def rsvp_event(
    event_id: UUID,
    response: Response,
    principal: Annotated[Principal, Depends(require_role(Role.PLAYER))],
    scope: Annotated[TenantScope, Depends(require_tenant_scope)],
    service: Annotated[RsvpService, Depends(get_rsvp_service)],
    ctx: RequestContextDep,
) -> RsvpPending | RsvpConfirmed:
    outcome = await service.request(
        principal.user_id, scope.trainer_id, event_id, act_user_id=principal.act, ctx=ctx
    )
    if outcome.approval is None:
        return RsvpConfirmed(
            event_id=outcome.event_id,
            player_profile_id=outcome.player_profile_id,
            status="confirmed",
        )
    response.status_code = HTTPStatus.ACCEPTED
    return RsvpPending(
        approval_id=outcome.approval.id, status="pending", expires_at=outcome.approval.expires_at
    )
