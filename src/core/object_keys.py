"""Object store prefixes that hold one user's files."""

from uuid import UUID


def avatar_prefix(user_id: UUID) -> str:
    return f"avatars/{user_id}/"


def logo_prefix(trainer_id: UUID) -> str:
    return f"logos/{trainer_id}/"


def logo_upload_prefix(trainer_id: UUID) -> str:
    return f"uploads/logos/{trainer_id}/"


def user_object_prefixes(user_id: UUID) -> tuple[str, str, str]:
    """Deleting an absent prefix is a no-op, so the role does not matter."""
    return avatar_prefix(user_id), logo_prefix(user_id), logo_upload_prefix(user_id)
