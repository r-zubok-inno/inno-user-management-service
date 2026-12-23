"""Included by `trainer/routes.py`, whose router makes every route trainer-only and scoped."""

from http import HTTPStatus
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Response

from src.api.deps import Principal, TenantScope, require_role, require_tenant_scope
from src.api.providers import get_share_link_service
from src.api.v1.common.pagination import PageDep
from src.api.v1.common.responses import error_responses
from src.api.v1.common.schemas import CursorPage
from src.api.v1.trainer.share_link_schemas import CreateShareLink, ShareLinkResponse
from src.core.errors import ErrorCode
from src.models.enums import Role, ShareLinkKind
from src.services.share_links import ShareLinkService

router = APIRouter(prefix="/share-links")

_ScopeDep = Annotated[TenantScope, Depends(require_tenant_scope)]
_ServiceDep = Annotated[ShareLinkService, Depends(get_share_link_service)]


@router.post(
    "",
    status_code=HTTPStatus.CREATED,
    response_model=ShareLinkResponse,
    summary="Create a share link",
    operation_id="trainer_create_share_link",
    responses=error_responses(
        ErrorCode.UNAUTHENTICATED,
        ErrorCode.FORBIDDEN,
        ErrorCode.NOT_FOUND,
        ErrorCode.COACH_ALREADY_ASSIGNED,
        ErrorCode.VALIDATION_ERROR,
    ),
)
async def create_share_link(
    body: CreateShareLink,
    principal: Annotated[Principal, Depends(require_role(Role.TRAINER))],
    scope: _ScopeDep,
    service: _ServiceDep,
) -> ShareLinkResponse:
    link = await service.create(
        trainer_id=scope.trainer_id,
        created_by=principal.user_id,
        kind=body.kind,
        target_email=str(body.target_email) if body.target_email else None,
    )
    return ShareLinkResponse.model_validate(link)


@router.get(
    "",
    response_model=CursorPage[ShareLinkResponse],
    summary="List my share links",
    operation_id="trainer_list_share_links",
    responses=error_responses(
        ErrorCode.UNAUTHENTICATED, ErrorCode.FORBIDDEN, ErrorCode.VALIDATION_ERROR
    ),
)
async def list_share_links(
    scope: _ScopeDep,
    service: _ServiceDep,
    page: PageDep,
    kind: ShareLinkKind | None = None,
    is_active: bool | None = None,
) -> CursorPage[ShareLinkResponse]:
    links, next_cursor = await service.list_links(
        scope.trainer_id, page, kind=kind, is_active=is_active
    )
    items = [ShareLinkResponse.model_validate(link) for link in links]
    return CursorPage(items=items, next_cursor=next_cursor)


@router.delete(
    "/{link_id}",
    status_code=HTTPStatus.NO_CONTENT,
    response_class=Response,
    summary="Deactivate a share link",
    operation_id="trainer_deactivate_share_link",
    responses=error_responses(ErrorCode.UNAUTHENTICATED, ErrorCode.FORBIDDEN, ErrorCode.NOT_FOUND),
)
async def deactivate_share_link(link_id: UUID, scope: _ScopeDep, service: _ServiceDep) -> Response:
    await service.deactivate(scope.trainer_id, link_id)
    return Response(status_code=HTTPStatus.NO_CONTENT)
