from uuid import UUID

from pydantic import BaseModel, ConfigDict

from src.api.v1.common.coaches import Certification
from src.models.enums import ShareLinkKind


class ShareLinkPreview(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    trainer_business_name: str
    trainer_slug: str
    logo_url: str | None
    kind: ShareLinkKind
    is_valid: bool = True  # always true on 200; an unusable code is a 404


class PublicBranding(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    business_name: str
    logo_url: str | None
    primary_colour: str | None
    secondary_colour: str | None


class PublicCoach(BaseModel):
    id: UUID
    display_name: str
    bio: str | None
    credentials: str | None
    certifications: list[Certification]
    trainer_business_name: str
