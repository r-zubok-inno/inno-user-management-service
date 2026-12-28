from dataclasses import dataclass
from datetime import timedelta
from re import compile as compile_pattern
from uuid import UUID, uuid4

from src.core.errors import DomainError, ErrorCode
from src.core.images import matches_magic
from src.core.ports import ObjectStorage, PresignedUpload, StoredObject
from src.db.session import UnitOfWork
from src.models.enums import UserStatus
from src.models.identity import Profile
from src.repositories.users import UserRepository
from src.services.storage_calls import discard_object, storage_call

MAX_AVATAR_BYTES = 5 * 1024 * 1024
_UPLOAD_TTL = timedelta(minutes=10)
_EXTENSIONS = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}
_OBJECT_NAME = compile_pattern(r"[0-9a-f]{32}\.(jpg|png|webp)")


@dataclass(frozen=True)
class AvatarUpload:
    object_key: str
    presigned: PresignedUpload


class AvatarService:
    def __init__(self, *, uow: UnitOfWork, users: UserRepository, storage: ObjectStorage) -> None:
        self._uow = uow
        self._users = users
        self._storage = storage

    async def upload_url(self, user_id: UUID, content_type: str, size_bytes: int) -> AvatarUpload:
        object_key = f"{_prefix(user_id)}{uuid4().hex}.{_EXTENSIONS[content_type]}"
        async with storage_call():
            presigned = await self._storage.presign_upload(
                key=object_key,
                content_type=content_type,
                size_bytes=size_bytes,
                expires_in=_UPLOAD_TTL,
            )
        return AvatarUpload(object_key, presigned)

    async def confirm(self, user_id: UUID, object_key: str) -> Profile:
        """Storage I/O happens outside transactions, so no row lock waits on the network."""
        extension = _extension_of(user_id, object_key)
        async with self._uow.begin():
            current = await self._users.get_profile(user_id)
        if current is None:
            raise _not_found()
        if current.avatar_key == object_key:
            return current  # retry of a confirmed upload
        # Copied now: the locked re-read below refreshes this same ORM object.
        key_before_checks = current.avatar_key
        async with storage_call():
            stored = await self._storage.describe(object_key)
        if stored is None:
            raise _not_found()
        is_accepted = _is_acceptable(stored, extension)
        if is_accepted:
            async with storage_call():
                is_accepted = await self._storage.scan(object_key)
        if not is_accepted:
            await discard_object(self._storage, object_key)
            raise DomainError(ErrorCode.UPLOAD_REJECTED, "The uploaded file was rejected.")
        async with self._uow.begin():
            user = await self._users.get_for_update(user_id)  # erasure takes the same lock
            if user is None or user.status is not UserStatus.ACTIVE:
                raise DomainError(ErrorCode.UNAUTHENTICATED, "Account is not active.")
            profile = await self._users.get_profile_for_update(user_id)
            if profile is None:
                raise _not_found()
            if profile.avatar_key == object_key:
                return profile  # an overlapping confirm of this key finished first
            if profile.avatar_key != key_before_checks:
                # Saving would restore a key that may be deleted, and delete the live one.
                raise DomainError(
                    ErrorCode.INVALID_STATE_TRANSITION,
                    "The avatar changed during this request.",
                )
            profile.avatar_key = object_key
        if key_before_checks is not None:
            await discard_object(self._storage, key_before_checks)
        return profile


def _prefix(user_id: UUID) -> str:
    return f"avatars/{user_id}/"


def _extension_of(user_id: UUID, object_key: str) -> str:
    """Only keys of the shape issued to this user; anything else is reported as missing."""
    prefix = _prefix(user_id)
    found = _OBJECT_NAME.fullmatch(object_key.removeprefix(prefix))
    if not object_key.startswith(prefix) or found is None:
        raise _not_found()
    return found.group(1)


def _is_acceptable(stored: StoredObject, extension: str) -> bool:
    """Size cap and magic bytes against the type declared at upload time (kept in the key)."""
    return stored.size_bytes <= MAX_AVATAR_BYTES and matches_magic(stored.head, extension)


def _not_found() -> DomainError:
    return DomainError(ErrorCode.NOT_FOUND, "Not found.")
