from datetime import date, datetime
from uuid import UUID

from pydantic import BaseModel, EmailStr, Field, ValidationInfo, field_validator

from src.api.v1.common.schemas import Password, StrictRequest
from src.models.enums import Gender, LinkSource, LinkStatus
from src.repositories.players import LinkRow
from src.services.players import PlayerView

_NOT_NULLABLE = ("display_name", "birth_date", "gender", "token_spend_requires_approval")


class EmergencyContact(StrictRequest):
    name: str = Field(min_length=1, max_length=120)
    phone: str = Field(min_length=1, max_length=32)
    relationship: str | None = Field(default=None, max_length=60)


class EmergencyContactOut(BaseModel):
    # Lenient on purpose: a stored row must never turn a read into a 500.
    name: str
    phone: str
    relationship: str | None = None


class CreateDependent(StrictRequest):
    display_name: str = Field(min_length=1, max_length=100)
    birth_date: date
    gender: Gender
    school: str | None = Field(default=None, max_length=255)
    jersey_number: int | None = Field(default=None, ge=0, le=99)
    emergency_contact: EmergencyContact | None = None
    trainer_ids: list[UUID] = Field(default_factory=list, max_length=20)
    token_spend_requires_approval: bool = True


class UpdateDependent(StrictRequest):
    display_name: str | None = Field(default=None, min_length=1, max_length=100)
    birth_date: date | None = None
    gender: Gender | None = None
    school: str | None = Field(default=None, max_length=255)
    jersey_number: int | None = Field(default=None, ge=0, le=99)
    emergency_contact: EmergencyContact | None = None
    token_spend_requires_approval: bool | None = None

    @field_validator(*_NOT_NULLABLE)
    @classmethod
    def _required_fields_cannot_be_null(cls, field_value: object, info: ValidationInfo) -> object:
        if field_value is None:
            raise ValueError(f"{info.field_name} cannot be null")
        return field_value


class AddTrainerLinkRequest(StrictRequest):
    trainer_id: UUID


class CreateChildLogin(StrictRequest):
    email: EmailStr | None = None
    # No "@": a username can never collide with another account's email at sign-in.
    username: str = Field(min_length=3, max_length=40, pattern=r"^[a-z0-9._-]+$")
    password: Password


class ChildLoginResponse(BaseModel):
    player_profile_id: UUID
    user_id: UUID
    username: str


class TrainerLinkOut(BaseModel):
    trainer_id: UUID
    business_name: str
    status: LinkStatus
    linked_at: datetime
    source: LinkSource


class PlayerProfileResponse(BaseModel):
    id: UUID
    display_name: str
    birth_date: date | None
    gender: Gender | None
    school: str | None
    jersey_number: int | None
    skill_level: str | None
    is_dependent: bool
    has_login: bool
    token_spend_requires_approval: bool
    emergency_contact: EmergencyContactOut | None
    links: list[TrainerLinkOut]


def to_link_out(link: LinkRow) -> TrainerLinkOut:
    return TrainerLinkOut(
        trainer_id=link.trainer_id,
        business_name=link.business_name,
        status=link.status,
        linked_at=link.linked_at,
        source=link.source,
    )


def to_player_response(view: PlayerView) -> PlayerProfileResponse:
    profile = view.profile
    return PlayerProfileResponse(
        id=profile.id,
        display_name=profile.display_name,
        birth_date=profile.birth_date,
        gender=profile.gender,
        school=profile.school,
        jersey_number=profile.jersey_number,
        skill_level=profile.skill_level,
        is_dependent=profile.is_dependent,
        has_login=profile.login_user_id is not None,
        token_spend_requires_approval=profile.token_spend_requires_approval,
        emergency_contact=(
            EmergencyContactOut.model_validate(profile.emergency_contact)
            if profile.emergency_contact
            else None
        ),
        links=[to_link_out(link) for link in view.links],
    )
