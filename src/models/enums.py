from enum import StrEnum


class Role(StrEnum):
    SUPER_ADMIN = "super_admin"
    TRAINER = "trainer"
    COACH = "coach"
    PLAYER = "player"


class UserStatus(StrEnum):
    PENDING = "pending"
    ACTIVE = "active"
    INACTIVE = "inactive"
    DELETED = "deleted"


class OneTimeTokenPurpose(StrEnum):
    PASSWORD_RESET = "password_reset"
    EMAIL_VERIFY = "email_verify"
    TRAINER_SETUP = "trainer_setup"
    EMAIL_CHANGE = "email_change"


class ShareLinkKind(StrEnum):
    PLAYER_STATIC = "player_static"
    COACH_UNIQUE = "coach_unique"


class ShareLinkEventKind(StrEnum):
    OPENED = "opened"
    REGISTERED = "registered"


class LinkStatus(StrEnum):
    ACTIVE = "active"
    INACTIVE = "inactive"


class LinkSource(StrEnum):
    SHARE_LINK = "share_link"
    PARENT = "parent"  # read only: rows written before 0008
    ADMIN = "admin"


class Gender(StrEnum):
    MALE = "male"
    FEMALE = "female"
    OTHER = "other"


class AvailabilitySubject(StrEnum):
    PLAYER = "player"  # subject_id = player_profiles.id
    COACH = "coach"  # subject_id = coach user id (decision P2-D2)


class ApprovalStatus(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    DENIED = "denied"
    EXPIRED = "expired"


class RsvpStatus(StrEnum):
    CONFIRMED = "confirmed"
    CANCELLED = "cancelled"
