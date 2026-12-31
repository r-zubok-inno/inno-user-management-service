"""One example per request and response body. A unit test validates each against its model."""

from typing import Any

from pydantic import BaseModel

from src.api.v1.admin import schemas as admin
from src.api.v1.auth import schemas as auth
from src.api.v1.common import availability
from src.api.v1.common import schemas as common
from src.api.v1.content import schemas as content
from src.api.v1.events import schemas as events
from src.api.v1.me import (
    approval_schemas,
    coach_schemas,
    payment_method_schemas,
    player_schemas,
)
from src.api.v1.me import schemas as me
from src.api.v1.public import schemas as public
from src.api.v1.trainer import branding_schemas, share_link_schemas
from src.api.v1.trainer.coach_schemas import CoachSummary

_ID = "0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5b"
_TRAINER_ID = "0190a1b2-0000-7000-8000-000000000001"
_AT = "2026-12-14T12:00:00Z"
_EMAIL = "user@example.com"
_PASSWORD = "example-passphrase-only"  # noqa: S105
_TOKEN = "example-opaque-token-0000000000"  # noqa: S105
_UPLOAD_KEY = "uploads/example-object"

_USER_BRIEF = {
    "id": _ID,
    "email": _EMAIL,
    "role": "player",
    "status": "active",
    "email_verified": True,
    "must_change_password": False,
}
_TOKEN_PAIR = {
    "access_token": _TOKEN,
    "refresh_token": _TOKEN,
    "token_type": "bearer",
    "expires_in": 900,
    "trainer_id": _TRAINER_ID,
}
_WINDOW = {"weekday": 0, "start_time": "16:00", "end_time": "18:00", "is_available": True}
_LINK = {
    "trainer_id": _TRAINER_ID,
    "business_name": "Acme Tennis",
    "status": "active",
    "linked_at": _AT,
    "source": "admin",
}
_PLAYER = {
    "id": _ID,
    "display_name": "Alex Doe",
    "birth_date": "2016-06-01",
    "gender": "female",
    "school": None,
    "jersey_number": 7,
    "skill_level": None,
    "is_dependent": True,
    "has_login": False,
    "token_spend_requires_approval": True,
    "emergency_contact": None,
    "links": [_LINK],
}
_APPROVAL = {
    "id": _ID,
    "player_profile_id": _ID,
    "trainer_id": _TRAINER_ID,
    "subject_type": "event",
    "subject_id": _ID,
    "amount_cents": 1500,
    "currency": "USD",
    "token_amount": None,
    "status": "pending",
    "requested_at": _AT,
    "expires_at": "2026-12-16T12:00:00Z",
    "responded_at": None,
    "parent_note": None,
}
_COACH_SUMMARY = {
    "id": _ID,
    "user_id": _ID,
    "display_name": "Sam Coach",
    "is_active": True,
    "is_public": True,
    "joined_at": _AT,
}
_SHARE_LINK = {
    "id": _ID,
    "code": "example-share-code",
    "kind": "player_static",
    "target_email": None,
    "expires_at": None,
    "max_uses": None,
    "use_count": 3,
    "is_active": True,
    "created_at": _AT,
}
_ADMIN_USER = {
    "id": _ID,
    "email": _EMAIL,
    "role": "coach",
    "status": "active",
    "first_name": "Sam",
    "last_name": "Coach",
    "created_at": _AT,
    "last_login_at": _AT,
}
_BRANDING = {
    "business_name": "Acme Tennis",
    "logo_url": None,
    "primary_colour": "#0055AA",
    "secondary_colour": "#FFFFFF",
}
_PROFILE = {
    "first_name": "Nina",
    "last_name": "Player",
    "phone": None,
    "school": None,
    "timezone": "Europe/Minsk",
    "avatar_url": None,
}
_NEW_EVENT = {
    "title": "Junior drills",
    "starts_at": "2026-12-20T16:00:00+03:00",
    "ends_at": "2026-12-20T17:00:00+03:00",
    "timezone": "Europe/Minsk",
    "price_cents": 2500,
}
_EVENT = {**_NEW_EVENT, "id": _ID, "trainer_id": _TRAINER_ID, "token_price": None}
_PAYMENT_METHOD = {"id": _ID, "created_at": _AT}
_UPLOAD_REQUEST = {"content_type": "image/png", "size_bytes": 204800}
_REASON = {"reason": "support ticket 4711"}

_CONTENT = {
    "id": _ID,
    "trainer_id": _TRAINER_ID,
    "title": "Warm-up",
    "body": "Text",
    "created_at": _AT,
}
EXAMPLES: dict[type[BaseModel], dict[str, Any]] = {
    # auth
    auth.LoginRequest: {"identifier": _EMAIL, "password": _PASSWORD},
    auth.RegisterRequest: {
        "email": _EMAIL,
        "password": _PASSWORD,
        "first_name": "Nina",
        "last_name": "Player",
        "timezone": "Europe/Minsk",
    },
    auth.RefreshRequest: {"refresh_token": _TOKEN},
    auth.LogoutRequest: {"refresh_token": _TOKEN},
    auth.SwitchContextRequest: {"trainer_id": _TRAINER_ID, "refresh_token": _TOKEN},
    auth.PasswordResetRequest: {"email": _EMAIL},
    auth.PasswordResetConfirm: {"token": _TOKEN, "new_password": _PASSWORD},
    auth.VerifyEmailRequest: {"token": _TOKEN},
    auth.EmailChangeConfirm: {"token": _TOKEN},
    auth.SetupRequest: {"token": _TOKEN, "new_password": _PASSWORD},
    auth.AcceptedResponse: {"status": "accepted"},
    auth.TokenPair: _TOKEN_PAIR,
    auth.AuthResponse: {**_TOKEN_PAIR, "user": _USER_BRIEF},
    auth.RegistrationResult: {
        "trainer_id": _TRAINER_ID,
        "linked_player_profile_ids": [_ID],
        "already_linked": False,
    },
    # common
    common.ConfirmUploadRequest: {"object_key": _UPLOAD_KEY},
    common.UploadUrlResponse: {
        "upload_url": "https://storage.example.com/upload",
        "object_key": _UPLOAD_KEY,
        "required_headers": {"Content-Type": "image/png"},
        "expires_at": _AT,
    },
    availability.ReplaceAvailabilityRequest: {"windows": [_WINDOW]},
    availability.AvailabilityResponse: {
        "timezone": "Europe/Minsk",
        "windows": [{"id": _ID, **_WINDOW}],
    },
    # events
    content.ContentResponse: _CONTENT,
    common.CursorPage[content.ContentResponse]: {"items": [_CONTENT], "next_cursor": None},
    events.CreateEvent: _NEW_EVENT,
    events.EventResponse: _EVENT,
    common.CursorPage[events.EventResponse]: {"items": [_EVENT], "next_cursor": None},
    events.RsvpPending: {"approval_id": _ID, "status": "pending", "expires_at": _AT},
    events.RsvpConfirmed: {"event_id": _ID, "player_profile_id": _ID, "status": "confirmed"},
    # payment methods
    payment_method_schemas.AddPaymentMethod: {"provider_token": "pm_example1234567890"},
    payment_method_schemas.PaymentMethodResponse: _PAYMENT_METHOD,
    common.CursorPage[payment_method_schemas.PaymentMethodResponse]: {
        "items": [_PAYMENT_METHOD],
        "next_cursor": None,
    },
    # me
    me.UpdateMe: {"first_name": "Nina", "timezone": "Europe/Minsk"},
    me.ChangePasswordRequest: {"current_password": _PASSWORD, "new_password": _PASSWORD},
    me.EmailChangeRequest: {"new_email": "new@example.com", "current_password": _PASSWORD},
    me.UploadUrlRequest: _UPLOAD_REQUEST,
    me.AvatarUploadResponse: {
        "upload_url": "https://storage.example.com/upload",
        "avatar_key": _UPLOAD_KEY,
        "required_headers": {"Content-Type": "image/png"},
        "expires_at": _AT,
    },
    me.ConfirmAvatarRequest: {"avatar_key": _UPLOAD_KEY},
    me.ProfileResponse: _PROFILE,
    me.MeResponse: {
        "user": _USER_BRIEF,
        "profile": _PROFILE,
        "trainer_id": _TRAINER_ID,
        "impersonated_by": None,
    },
    me.ContextsResponse: {
        "items": [
            {
                "trainer_id": _TRAINER_ID,
                "business_name": "Acme Tennis",
                "slug": "acme",
                "logo_url": None,
                "is_current": True,
                "linked_player_profile_ids": [_ID],
            }
        ]
    },
    coach_schemas.UpdateCoachProfile: {"bio": "Junior coach", "is_public": True},
    coach_schemas.CoachProfileResponse: {
        "id": _ID,
        "trainer_id": _TRAINER_ID,
        "bio": "Junior coach",
        "credentials": None,
        "certifications": [{"name": "Level 1", "issuer": None, "year": 2024}],
        "is_public": True,
        "is_active": True,
        "joined_at": _AT,
    },
    player_schemas.CreateDependent: {
        "display_name": "Alex Doe",
        "birth_date": "2016-06-01",
        "gender": "female",
        "trainer_ids": [_TRAINER_ID],
    },
    player_schemas.UpdateDependent: {"jersey_number": 7},
    player_schemas.AddTrainerLinkRequest: {"trainer_id": _TRAINER_ID},
    player_schemas.CreateChildLogin: {"username": "alex.doe", "password": _PASSWORD},
    player_schemas.ChildLoginResponse: {
        "player_profile_id": _ID,
        "user_id": _ID,
        "username": "alex.doe",
    },
    player_schemas.TrainerLinkOut: _LINK,
    player_schemas.PlayerProfileResponse: _PLAYER,
    common.CursorPage[player_schemas.PlayerProfileResponse]: {
        "items": [_PLAYER],
        "next_cursor": None,
    },
    approval_schemas.DenyApprovalRequest: {"parent_note": "Not this week"},
    approval_schemas.ApprovalResponse: _APPROVAL,
    common.CursorPage[approval_schemas.ApprovalResponse]: {
        "items": [_APPROVAL],
        "next_cursor": None,
    },
    # trainer
    share_link_schemas.CreateShareLink: {"kind": "player_static"},
    share_link_schemas.ShareLinkResponse: _SHARE_LINK,
    common.CursorPage[share_link_schemas.ShareLinkResponse]: {
        "items": [_SHARE_LINK],
        "next_cursor": None,
    },
    CoachSummary: _COACH_SUMMARY,
    common.CursorPage[CoachSummary]: {"items": [_COACH_SUMMARY], "next_cursor": None},
    branding_schemas.UpdateBranding: {"primary_colour": "#0055AA"},
    branding_schemas.LogoUploadRequest: _UPLOAD_REQUEST,
    branding_schemas.BrandingResponse: {
        **_BRANDING,
        "slug": "acme",
        "address": None,
        "website": "https://acme.example.com",
        "description": None,
    },
    # public
    public.PublicBranding: _BRANDING,
    public.ShareLinkPreview: {
        "trainer_business_name": "Acme Tennis",
        "trainer_slug": "acme",
        "logo_url": None,
        "kind": "player_static",
        "is_valid": True,
    },
    public.PublicCoach: {
        "id": _ID,
        "display_name": "Sam Coach",
        "bio": None,
        "credentials": None,
        "certifications": [],
        "trainer_business_name": "Acme Tennis",
    },
    # admin
    admin.ImpersonateRequest: _REASON,
    admin.ImpersonationResponse: {
        **_TOKEN_PAIR,
        "session_id": _ID,
        "expires_at": _AT,
        "target_user_id": _ID,
    },
    admin.AdminUpdateUser: {"email_verified": True},
    admin.ProvisionTrainer: {
        "email": _EMAIL,
        "first_name": "Toni",
        "last_name": "Trainer",
        "business_name": "Acme Tennis",
        "slug": "acme",
    },
    admin.ProvisionTrainerResponse: {
        "id": _TRAINER_ID,
        "email": _EMAIL,
        "business_name": "Acme Tennis",
        "slug": "acme",
        "status": "pending",
    },
    admin.StatusChangeRequest: _REASON,
    admin.EraseRequest: _REASON,
    admin.ErasureResponse: {
        "user_id": _ID,
        "erased_at": _AT,
        "legal_retention_until": "2033-12-14",
        "erased_dependent_count": 0,
    },
    admin.AdminUserDetail: {
        **_ADMIN_USER,
        "phone": None,
        "timezone": "UTC",
        "email_verified": True,
        "must_change_password": False,
        "deleted_at": None,
        "trainer_profile": None,
        "coach_profile": {"trainer_id": _TRAINER_ID, "is_active": True},
    },
    common.CursorPage[admin.AdminUserSummary]: {"items": [_ADMIN_USER], "next_cursor": None},
}
