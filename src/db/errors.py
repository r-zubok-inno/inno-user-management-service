from re import compile as compile_pattern

from sqlalchemy.exc import IntegrityError

from src.core.errors import DomainError, ErrorCode

_CONSTRAINT_NAME = compile_pattern(r'constraint "([^"]+)"')
_BY_CONSTRAINT: dict[str, tuple[ErrorCode, str]] = {
    "uq_users_email": (ErrorCode.EMAIL_TAKEN, "Email is already in use."),
    "uq_users_username": (ErrorCode.USERNAME_TAKEN, "Username is already in use."),
    "uq_trainer_profiles_slug": (ErrorCode.SLUG_TAKEN, "Slug is already in use."),
    "uq_coach_one_active_trainer": (
        ErrorCode.COACH_ALREADY_ASSIGNED,
        "Coach is already active under a trainer.",
    ),
    "ex_availability_no_overlap": (
        ErrorCode.OVERLAPPING_WINDOWS,
        "Availability windows overlap.",
    ),
    "ck_availability_windows_time_order": (
        ErrorCode.VALIDATION_ERROR,
        "start_time must be before end_time.",
    ),
}


def translate_integrity_error(exc: IntegrityError) -> DomainError | None:
    """Only the constraint NAME is read; the DETAIL line carries row values (PII) and is dropped."""
    found = _CONSTRAINT_NAME.search(str(exc.orig))
    mapped = _BY_CONSTRAINT.get(found.group(1)) if found else None
    if mapped is None:
        return None
    code, message = mapped
    return DomainError(code, message)
