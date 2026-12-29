from typing import Annotated

from fastapi import APIRouter, Depends

from src.api.deps import TenantScope, require_role, require_tenant_scope
from src.api.providers import get_event_service
from src.api.v1.common.pagination import PageDep
from src.api.v1.common.responses import error_responses
from src.api.v1.common.schemas import CursorPage
from src.api.v1.events.schemas import EventResponse
from src.core.errors import ErrorCode
from src.models.enums import Role
from src.services.events import EventService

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
