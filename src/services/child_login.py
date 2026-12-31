from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID, uuid7

from src.core.errors import DomainError, ErrorCode
from src.core.ports import JobName
from src.core.security import PasswordHasher
from src.core.synthetic_email import new_child_email
from src.db.session import UnitOfWork
from src.models.enums import OneTimeTokenPurpose, Role, UserStatus
from src.models.identity import Profile, User
from src.models.profiles import PlayerProfile
from src.repositories.players import PlayerRepository
from src.repositories.users import UserRepository
from src.services.audit import AuditService
from src.services.players import PlayerService
from src.services.token_issuer import OneTimeTokenIssuer


@dataclass(frozen=True)
class ChildLogin:
    player_profile_id: UUID
    user_id: UUID
    username: str


class ChildLoginService:
    """Credentials for a dependent live on a separate users row (FR-036, D-07)."""

    def __init__(
        self,
        *,
        uow: UnitOfWork,
        users: UserRepository,
        players: PlayerRepository,
        player_service: PlayerService,
        hasher: PasswordHasher,
        issuer: OneTimeTokenIssuer,
        audit: AuditService,
        verify_ttl: timedelta,
    ) -> None:
        self._uow = uow
        self._users = users
        self._players = players
        self._player_service = player_service
        self._hasher = hasher
        self._issuer = issuer
        self._audit = audit
        self._verify_ttl = verify_ttl

    async def create(
        self, owner_id: UUID, player_id: UUID, *, username: str, password: str, email: str | None
    ) -> ChildLogin:
        async with self._uow.begin():
            await self._player_service.forbid_child(owner_id)
            display_name = (await self._dependent_without_login(owner_id, player_id)).display_name
        # Policy and hashing run outside any transaction (CPU bound).
        user_inputs = [username, display_name, *([email] if email else [])]
        await self._hasher.validate_policy(password, user_inputs=user_inputs)
        password_hash = await self._hasher.hash(password)
        async with self._uow.begin():
            # Owner row first: erasure of the parent takes the same lock, so it either sees the
            # new login or this call sees an account that is no longer active.
            owner = await self._users.get_for_update(owner_id)
            owner_profile = await self._users.get_profile(owner_id)
            if owner is None or owner.status is not UserStatus.ACTIVE or owner_profile is None:
                raise _not_found()
            dependent = await self._dependent_without_login(owner_id, player_id, for_update=True)
            user = User(
                id=uuid7(),
                email=email or new_child_email(),
                username=username,
                password_hash=password_hash,
                role=Role.PLAYER,
                status=UserStatus.ACTIVE,
            )
            profile = Profile(
                user_id=user.id,
                first_name=dependent.display_name,
                last_name=owner_profile.last_name,
                timezone=owner_profile.timezone,
            )
            # Flushes the users row, so a taken username or email fails here and the UnitOfWork
            # translates it. No pre-check: it would race anyway.
            await self._users.add(user, profile)
            dependent.login_user_id = user.id
            if email is not None:
                await self._issuer.issue(
                    user.id,
                    OneTimeTokenPurpose.EMAIL_VERIFY,
                    self._verify_ttl,
                    JobName.SEND_VERIFICATION_EMAIL,
                )
            self._audit.record(
                "player.child_login_created",
                actor_user_id=owner_id,
                target_type="player_profile",
                target_id=dependent.id,
            )
        return ChildLogin(player_id, user.id, username)

    async def _dependent_without_login(
        self, owner_id: UUID, player_id: UUID, *, for_update: bool = False
    ) -> PlayerProfile:
        dependent = await self._players.get_owned_dependent(
            owner_id, player_id, for_update=for_update
        )
        if dependent is None:
            raise _not_found()
        if dependent.login_user_id is not None:
            raise DomainError(ErrorCode.INVALID_STATE_TRANSITION, "Dependent already has a login.")
        return dependent


def _not_found() -> DomainError:
    return DomainError(ErrorCode.NOT_FOUND, "Not found.")
