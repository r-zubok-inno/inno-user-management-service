"""Unauthenticated routes, rate limited per IP."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Response

from src.api.deps import RequestContextDep, ip_rate_limit
from src.api.providers import (
    get_branding_service,
    get_coach_service,
    get_share_link_service,
)
from src.api.v1.common.responses import error_responses
from src.api.v1.public.schemas import PublicBranding, PublicCoach, ShareLinkPreview
from src.core.errors import ErrorCode
from src.services.branding import BrandingService
from src.services.coaches import CoachService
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


@router.get(
    "/coaches/{coach_id}",
    response_model=PublicCoach,
    summary="Public coach profile",
    operation_id="public_coach_profile",
    responses=error_responses(ErrorCode.NOT_FOUND, ErrorCode.RATE_LIMITED),
)
async def public_coach(
    coach_id: UUID, service: Annotated[CoachService, Depends(get_coach_service)]
) -> PublicCoach:
    row = await service.get_public(coach_id)
    return PublicCoach.model_validate(
        {
            "id": row.coach.id,
            "display_name": row.display_name,
            "bio": row.coach.bio,
            "credentials": row.coach.credentials,
            "certifications": row.coach.certifications,
            "trainer_business_name": row.trainer_business_name,
        }
    )


@router.get(
    "/trainers/{slug}/branding",
    response_model=PublicBranding,
    summary="Branding of a trainer",
    operation_id="public_trainer_branding",
    responses=error_responses(
        ErrorCode.NOT_FOUND, ErrorCode.VALIDATION_ERROR, ErrorCode.RATE_LIMITED
    ),
)
async def public_branding(
    slug: Annotated[str, Path(max_length=60, pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$")],
    response: Response,
    service: Annotated[BrandingService, Depends(get_branding_service)],
) -> PublicBranding:
    view = await service.public_branding(slug)
    response.headers["Cache-Control"] = "public, max-age=300"
    return PublicBranding.model_validate(view)
