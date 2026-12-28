from enum import StrEnum

from pydantic import AnyHttpUrl, BaseModel, ConfigDict, Field, field_validator

from src.api.v1.common.schemas import HexColour, StrictRequest
from src.services.branding import MAX_LOGO_BYTES


class LogoContentType(StrEnum):
    PNG = "image/png"
    SVG = "image/svg+xml"
    WEBP = "image/webp"


class BrandingResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    business_name: str
    slug: str
    logo_url: str | None
    primary_colour: str | None
    secondary_colour: str | None
    address: str | None
    website: str | None
    description: str | None


class UpdateBranding(StrictRequest):
    business_name: str | None = Field(default=None, min_length=1, max_length=150)
    primary_colour: HexColour | None = None
    secondary_colour: HexColour | None = None
    address: str | None = Field(default=None, max_length=255)
    website: AnyHttpUrl | None = None
    description: str | None = Field(default=None, max_length=2000)

    @field_validator("business_name")
    @classmethod
    def _business_name_not_null(cls, name: str | None) -> str:
        if name is None:
            raise ValueError("must not be null")
        return name

    @field_validator("website")
    @classmethod
    def _website_fits_column(cls, url: AnyHttpUrl | None) -> AnyHttpUrl | None:
        if url is not None and len(str(url)) > 255:
            raise ValueError("must be at most 255 characters")
        return url


class LogoUploadRequest(StrictRequest):
    content_type: LogoContentType
    size_bytes: int = Field(gt=0, le=MAX_LOGO_BYTES)
