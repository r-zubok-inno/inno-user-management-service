from pydantic import BaseModel, ConfigDict

from src.models.enums import ShareLinkKind


class ShareLinkPreview(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    trainer_business_name: str
    trainer_slug: str
    logo_url: str | None
    kind: ShareLinkKind
    is_valid: bool = True  # always true on 200; an unusable code is a 404
