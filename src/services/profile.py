from collections.abc import Mapping
from uuid import UUID

from src.core.errors import DomainError, ErrorCode
from src.core.ports import ObjectStorage
from src.db.session import UnitOfWork
from src.models.enums import UserStatus
from src.models.identity import Profile, User
from src.repositories.players import PlayerRepository
from src.repositories.users import UserRepository

_EDITABLE = frozenset({"first_name", "last_name", "phone", "school", "timezone"})
_CHILD_EDITABLE = frozenset({"school", "timezone"})


class ProfileService:
    def __init__(
        self,
        *,
        uow: UnitOfWork,
        users: UserRepository,
        players: PlayerRepository,
        storage: ObjectStorage,
    ) -> None:
        self._uow = uow
        self._players = players
        self._users = users
        self._storage = storage

    def avatar_url(self, profile: Profile) -> str | None:
        return self._storage.url_for(profile.avatar_key) if profile.avatar_key else None

    async def get_me(self, user_id: UUID) -> tuple[User, Profile]:
        async with self._uow.begin():
            return await self._load(user_id)

    async def update_me(
        self, user_id: UUID, changes: Mapping[str, str | None]
    ) -> tuple[User, Profile]:
        """`changes` holds only fields the client sent (model_dump(exclude_unset=True))."""
        async with self._uow.begin():
            # Row lock: erasure must not commit between this check and the write.
            locked = await self._users.get_for_update(user_id)
            if locked is None or locked.status is not UserStatus.ACTIVE:
                raise DomainError(ErrorCode.UNAUTHENTICATED, "Account is not active.")
            refused = sorted(set(changes) - _CHILD_EDITABLE)
            if refused and await self._players.is_child_login(user_id):
                raise DomainError(
                    ErrorCode.CHILD_FORBIDDEN,
                    "Ask your parent to change these fields.",
                    details={"fields": ",".join(refused)},
                )
            user, profile = await self._load(user_id)
            for name, new_value in changes.items():
                if name in _EDITABLE:
                    setattr(profile, name, new_value)
            return user, profile

    async def _load(self, user_id: UUID) -> tuple[User, Profile]:
        user = await self._users.get_by_id(user_id)
        profile = await self._users.get_profile(user_id)
        if user is None or profile is None:
            raise DomainError(ErrorCode.NOT_FOUND, "Profile not found.")
        return user, profile
