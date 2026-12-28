from dataclasses import dataclass
from uuid import UUID

from src.core.availability import Window, has_overlap
from src.core.errors import DomainError, ErrorCode
from src.db.session import UnitOfWork
from src.models.enums import AvailabilitySubject, Role, UserStatus
from src.models.profiles import AvailabilityWindow
from src.repositories.availability import AvailabilityRepository
from src.repositories.coaches import CoachRepository
from src.repositories.players import PlayerRepository
from src.repositories.users import UserRepository


@dataclass(frozen=True)
class Subject:
    type: AvailabilitySubject
    id: UUID
    timezone: str


@dataclass(frozen=True)
class Week:
    timezone: str
    windows: list[AvailabilityWindow]


class AvailabilityService:
    def __init__(
        self,
        *,
        uow: UnitOfWork,
        availability: AvailabilityRepository,
        players: PlayerRepository,
        coaches: CoachRepository,
        users: UserRepository,
    ) -> None:
        self._uow = uow
        self._availability = availability
        self._players = players
        self._coaches = coaches
        self._users = users

    async def get_own(self, user_id: UUID, role: Role) -> Week:
        async with self._uow.begin():
            return await self._read(await self._own_subject(user_id, role))

    async def replace_own(self, user_id: UUID, role: Role, windows: list[Window]) -> Week:
        _check_windows(windows)
        async with self._uow.begin():
            await self._lock_active_caller(user_id)
            return await self._write(await self._own_subject(user_id, role), windows)

    async def get_dependent(self, owner_id: UUID, player_id: UUID) -> Week:
        async with self._uow.begin():
            return await self._read(await self._dependent_subject(owner_id, player_id))

    async def replace_dependent(
        self, owner_id: UUID, player_id: UUID, windows: list[Window]
    ) -> Week:
        _check_windows(windows)
        async with self._uow.begin():
            await self._lock_active_caller(owner_id)
            return await self._write(await self._dependent_subject(owner_id, player_id), windows)

    async def get_for_trainer_player(self, trainer_id: UUID, player_id: UUID) -> Week:
        async with self._uow.begin():
            profile = await self._players.get_linked_player(trainer_id, player_id)
            if profile is None:
                raise _not_found()
            subject = Subject(
                AvailabilitySubject.PLAYER, profile.id, await self._timezone(profile.owner_user_id)
            )
            return await self._read(subject)

    async def get_for_trainer_coach(self, trainer_id: UUID, coach_id: UUID) -> Week:
        async with self._uow.begin():
            coach = await self._coaches.get_for_trainer(trainer_id, coach_id)
            if coach is None:
                raise _not_found()
            subject = Subject(
                AvailabilitySubject.COACH, coach.user_id, await self._timezone(coach.user_id)
            )
            return await self._read(subject)

    async def get_coach_week(self, user_id: UUID) -> Week:
        """Cross-tenant on purpose (FR-041): the calling route must require a super_admin."""
        async with self._uow.begin():
            if await self._coaches.get_active_by_user(user_id) is None:
                raise _not_found()
            subject = Subject(AvailabilitySubject.COACH, user_id, await self._timezone(user_id))
            return await self._read(subject)

    async def _own_subject(self, user_id: UUID, role: Role) -> Subject:
        if role is Role.COACH:  # decision P2-D2
            return Subject(AvailabilitySubject.COACH, user_id, await self._timezone(user_id))
        profile = await self._players.own_profile(user_id)
        if profile is None:
            raise _not_found()
        # One timezone per subject: a child login, the parent and the trainer read the same week.
        timezone = await self._timezone(profile.owner_user_id)
        return Subject(AvailabilitySubject.PLAYER, profile.id, timezone)

    async def _dependent_subject(self, owner_id: UUID, player_id: UUID) -> Subject:
        profile = await self._players.get_owned_dependent(owner_id, player_id)
        if profile is None:
            raise _not_found()
        return Subject(AvailabilitySubject.PLAYER, profile.id, await self._timezone(owner_id))

    async def _lock_active_caller(self, user_id: UUID) -> None:
        """Serialises with erasure, which locks the same rows, so no week is written after it."""
        user = await self._users.get_for_update(user_id)
        if user is None or user.status is not UserStatus.ACTIVE:
            raise _not_found()

    async def _timezone(self, user_id: UUID) -> str:
        profile = await self._users.get_profile(user_id)
        return profile.timezone if profile else "UTC"

    async def _read(self, subject: Subject) -> Week:
        return Week(subject.timezone, await self._availability.list_for(subject.type, subject.id))

    async def _write(self, subject: Subject, windows: list[Window]) -> Week:
        await self._availability.replace(subject.type, subject.id, windows)
        return await self._read(subject)


def _check_windows(windows: list[Window]) -> None:
    if has_overlap(windows):
        raise DomainError(ErrorCode.OVERLAPPING_WINDOWS, "Availability windows overlap.")


def _not_found() -> DomainError:
    return DomainError(ErrorCode.NOT_FOUND, "Not found.")
