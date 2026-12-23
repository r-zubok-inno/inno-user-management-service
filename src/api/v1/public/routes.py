"""Unauthenticated routes, rate limited per IP."""

from typing import Annotated

from fastapi import APIRouter, Depends

from src.api.deps import RequestContextDep, ip_rate_limit
from src.api.providers import get_share_link_service
from src.api.v1.common.responses import error_responses
from src.api.v1.public.schemas import ShareLinkPreview
from src.core.errors import ErrorCode
from src.services.share_links import ShareLinkService

router = APIRouter(prefix="/public", tags=["public"], dependencies=[Depends(ip_rate_limit)])


@router.get(
    "/share-links/{code}",
    response_model=ShareLinkPreview,
    summary="Preview a share link",
    operation_id="public_share_link_preview",
    responses=error_responses(ErrorCode.SHARE_LINK_INVALID, ErrorCode.RATE_LIMITED),
)
async def preview_share_link(
    code: str,
    ctx: RequestContextDep,
    service: Annotated[ShareLinkService, Depends(get_share_link_service)],
) -> ShareLinkPreview:
    return ShareLinkPreview.model_validate(await service.preview(code, ctx))
