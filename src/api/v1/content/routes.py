from typing import Annotated

from fastapi import APIRouter, Depends

from src.api.deps import TenantScope, require_role, require_tenant_scope
from src.api.providers import get_content_service
from src.api.v1.common.pagination import PageDep
from src.api.v1.common.responses import error_responses
from src.api.v1.common.schemas import CursorPage
from src.api.v1.content.schemas import ContentResponse
from src.core.errors import ErrorCode
from src.models.enums import Role
from src.services.content import ContentService

router = APIRouter(
    prefix="/content",
    tags=["content"],
    dependencies=[Depends(require_role(Role.PLAYER)), Depends(require_tenant_scope)],
)


@router.get(
    "",
    response_model=CursorPage[ContentResponse],
    summary="Content of the current trainer",
    operation_id="content_list",
    responses=error_responses(
        ErrorCode.UNAUTHENTICATED, ErrorCode.FORBIDDEN, ErrorCode.VALIDATION_ERROR
    ),
)
async def list_content(
    page: PageDep,
    scope: Annotated[TenantScope, Depends(require_tenant_scope)],
    service: Annotated[ContentService, Depends(get_content_service)],
) -> CursorPage[ContentResponse]:
    items, next_cursor = await service.list_for_trainer(scope.trainer_id, page)
    return CursorPage(
        items=[ContentResponse.model_validate(item) for item in items], next_cursor=next_cursor
    )
