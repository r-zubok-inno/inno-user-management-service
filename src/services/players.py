from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from uuid import UUID, uuid7

from src.core.errors import DomainError, ErrorCode
from src.core.pagination import Cursor, PageRequest, build_page
from src.core.ports import Clock, RsvpGateway
from src.db.session import UnitOfWork
from src.models.enums import Gender, LinkSource, LinkStatus, UserStatus
from src.models.profiles import PlayerProfile, TrainerPlayerLink
from src.repositories.players import LinkRow, PlayerRepository
from src.repositories.refresh_tokens import RefreshTokenRepository
from src.repositories.tenancy import TenancyRepository
from src.repositories.users import UserRepository
from src.services.audit import AuditService
from src.services.commitments import CommitmentGuard
from src.services.principal_cache import PrincipalCache, invalidate_after_commit

MIN_AGE = 1
_DELETE_ATTEMPTS = 3
MAX_AGE = 18
_EDITABLE = frozenset(
    {
        "display_name",
        "birth_date",
        "gender",
        "school",
        "jersey_number",
        "emergency_contact",
        "token_spend_requires_approval",
    }
)

type FieldValue = str | int | bool | date | Gender | dict[str, str | None] | None


@dataclass(frozen=True)
class NewDependent:
    display_name: str
    birth_date: date
    gender: Gender
    school: str | None
    jersey_number: int | None
    emergency_contact: dict[str, str | None] | None
    trainer_ids: Sequence[UUID]
    token_spend_requires_approval: bool


@dataclass(frozen=True)
class PlayerView:
    profile: PlayerProfile
    links: list[LinkRow]


def age_in_years(birth_date: date, today: date) -> int:
    years = today.year - birth_date.year
    if (today.month, today.day) < (birth_date.month, birth_date.day):
        years -= 1
    return years


class PlayerService:
    def __init__(
        self,
        *,
        uow: UnitOfWork,
        players: PlayerRepository,
        users: UserRepository,
        tenancy: TenancyRepository,
        refresh_tokens: RefreshTokenRepository,
        audit: AuditService,
        rsvp: RsvpGateway,
        principal_cache: PrincipalCache,
        clock: Clock,
    ) -> None:
        self._uow = uow
        self._players = players
        self._users = users
        self._tenancy = tenancy
        self._refresh_tokens = refresh_tokens
        self._audit = audit
        self._commitments = CommitmentGuard(rsvp)
        self._cache = principal_cache
        self._clock = clock

    async def create(
        self, owner_id: UUID, data: NewDependent, *, allow_duplicate: bool
    ) -> PlayerView:
        async with self._uow.begin():
            await self._lock_active_owner(owner_id)
            await self.forbid_child(owner_id)
            self._check_age(data.birth_date)
            linked = set(await self._tenancy.player_trainer_ids(owner_id))
            if not set(data.trainer_ids) <= linked:
                raise _not_found()
            duplicate = await self._players.has_duplicate(
                owner_id, data.display_name, data.birth_date
            )
            if duplicate and not allow_duplicate:
                raise DomainError(ErrorCode.DUPLICATE_PLAYER, "A dependent with this name exists.")
            profile = PlayerProfile(
                id=uuid7(),
                owner_user_id=owner_id,
                display_name=data.display_name,
                birth_date=data.birth_date,
                gender=data.gender,
                school=data.school,
                jersey_number=data.jersey_number,
                is_dependent=True,
                emergency_contact=data.emergency_contact,
                token_spend_requires_approval=data.token_spend_requires_approval,
            )
            self._players.add(profile)
            now = self._clock.now()
            for trainer_id in dict.fromkeys(data.trainer_ids):
                if not await self._users.lock_active_trainer_for_share(trainer_id):
                    raise _not_found()
                share_link_id = await self._players.own_share_link_id(owner_id, trainer_id)
                self._players.add_link(_new_link(trainer_id, profile.id, now, share_link_id))
            return await self._view(profile)

    async def list_dependents(
        self, owner_id: UUID, page: PageRequest
    ) -> tuple[list[PlayerView], str | None]:
        async with self._uow.begin():
            rows = await self._players.list_owned_dependents(owner_id, page)
            profiles, next_cursor = build_page(
                rows, page.limit, key=lambda row: Cursor(row.created_at, row.id)
            )
            links = await self._players.links_for([profile.id for profile in profiles])
            views = [PlayerView(profile, links.get(profile.id, [])) for profile in profiles]
            return views, next_cursor

    async def get(self, owner_id: UUID, player_id: UUID) -> PlayerView:
        async with self._uow.begin():
            return await self._view(await self._owned(owner_id, player_id))

    async def update(
        self,
        owner_id: UUID,
        player_id: UUID,
        changes: Mapping[str, FieldValue],
        *,
        allow_duplicate: bool = False,
    ) -> PlayerView:
        """`changes` is `model_dump(exclude_unset=True)` of the request."""
        async with self._uow.begin():
            await self._lock_active_owner(owner_id)
            profile = await self._owned(owner_id, player_id)
            birth_date = changes.get("birth_date")
            if isinstance(birth_date, date):
                self._check_age(birth_date)
            new_name = changes.get("display_name", profile.display_name)
            new_birth_date = birth_date if isinstance(birth_date, date) else profile.birth_date
            identity_changed = (new_name, new_birth_date) != (
                profile.display_name,
                profile.birth_date,
            )
            # The create-time duplicate rule must not be bypassable through PATCH.
            if identity_changed and new_birth_date is not None and not allow_duplicate:
                await self._ensure_not_duplicate(
                    owner_id, str(new_name), new_birth_date, profile.id
                )
            for name, new_value in changes.items():
                if name in _EDITABLE:
                    setattr(profile, name, new_value)
            return await self._view(profile)

    async def delete(self, owner_id: UUID, player_id: UUID) -> None:
        """Soft delete; a child login is disabled with it.

        Phase 1 reads the active trainer ids without locks, phase 2 checks commitments with no
        connection held, phase 3 locks and deactivates. If a link appeared between phases 1 and 3
        the check is repeated. Phase 3 repeats the check under the link locks.
        """
        for _ in range(_DELETE_ATTEMPTS):
            async with self._uow.begin():
                await self.forbid_child(owner_id)
                profile = await self._owned(owner_id, player_id)
                checked = {link.trainer_id for link in await self._players.active_links(profile.id)}
            await self._commitments.ensure_none(player_id, sorted(checked))
            async with self._uow.begin():
                # Owner row first, as in erasure, so the two cannot deadlock.
                await self._lock_active_owner(owner_id)
                profile = await self._owned(owner_id, player_id, for_update=True)
                links = await self._players.active_links(profile.id, for_update=True)
                if {link.trainer_id for link in links} <= checked:
                    # Again under the link locks: a booking may have landed since phase 2.
                    await self._commitments.ensure_none(player_id, sorted(checked))
                    for link in links:
                        link.status = LinkStatus.INACTIVE
                    profile.is_active = False
                    login_user_id = profile.login_user_id
                    if login_user_id is not None:
                        await self._disable_child_login(owner_id, login_user_id)
                    break
        else:
            raise DomainError(ErrorCode.NOT_AVAILABLE, "Links keep changing; retry the request.")
        if login_user_id is not None:
            await invalidate_after_commit(self._cache.invalidate(login_user_id), user_count=1)

    async def add_trainer(
        self, owner_id: UUID, player_id: UUID, trainer_id: UUID
    ) -> tuple[LinkRow, bool]:
        """Returns the link and whether it is new (reactivation counts as new)."""
        async with self._uow.begin():
            await self.forbid_child(owner_id)
            await self._lock_active_owner(owner_id)
            profile = await self._owned(owner_id, player_id, for_update=True)
            # Blocks erasure and deactivation of the trainer until commit (TASK-002 R-02).
            if not await self._users.lock_active_trainer_for_share(trainer_id):
                raise _not_found()
            link = await self._players.get_link(trainer_id, profile.id, for_update=True)
            is_new = link is None or link.status is LinkStatus.INACTIVE
            if is_new:
                # Only a new or restored link needs the parent's own link (01.04#1).
                if trainer_id not in await self._tenancy.player_trainer_ids(owner_id):
                    raise _not_found()
                share_link_id = await self._players.own_share_link_id(owner_id, trainer_id)
                now = self._clock.now()
                if link is None:
                    self._players.add_link(_new_link(trainer_id, profile.id, now, share_link_id))
                else:
                    link.status = LinkStatus.ACTIVE
                    link.linked_at = now
                    link.share_link_id = share_link_id
                    link.source = _inherited_source(share_link_id)
            links = await self._players.links_for([profile.id])
            added = next(row for row in links[profile.id] if row.trainer_id == trainer_id)
            login_user_id = profile.login_user_id
        if is_new and login_user_id is not None:
            await invalidate_after_commit(self._cache.invalidate(login_user_id), user_count=1)
        return added, is_new

    async def remove_trainer(self, owner_id: UUID, player_id: UUID, trainer_id: UUID) -> None:
        """Soft unlink. Commitments are checked twice, as in `delete`."""
        async with self._uow.begin():
            await self.forbid_child(owner_id)
            await self._owned(owner_id, player_id)
            link = await self._players.get_link(trainer_id, player_id)
            if link is None or link.status is LinkStatus.INACTIVE:
                raise _not_found()
        await self._commitments.ensure_none(player_id, [trainer_id])
        async with self._uow.begin():
            profile = await self._owned(owner_id, player_id, for_update=True)
            link = await self._players.get_link(trainer_id, player_id, for_update=True)
            if link is None or link.status is LinkStatus.INACTIVE:
                return  # lost a race with another unlink: the end state is the requested one
            # Again under the link lock: a booking may have landed since the unlocked check.
            await self._commitments.ensure_none(player_id, [trainer_id])
            link.status = LinkStatus.INACTIVE
            login_user_id = profile.login_user_id
        if login_user_id is not None:
            await invalidate_after_commit(self._cache.invalidate(login_user_id), user_count=1)

    async def forbid_child(self, user_id: UUID) -> None:
        """Shared with the link and child-login operations."""
        if await self._players.is_child_login(user_id):
            raise DomainError(ErrorCode.CHILD_FORBIDDEN, "Child accounts cannot do this.")

    async def _disable_child_login(self, owner_id: UUID, login_user_id: UUID) -> None:
        """Without this the removed child could still sign in and rotate refresh tokens."""
        # The row lock makes a concurrent sign-in either finish first (and be revoked here) or
        # see the INACTIVE status.
        child = await self._users.get_for_update(login_user_id)
        if child is None or child.status is not UserStatus.ACTIVE:
            return
        child.status = UserStatus.INACTIVE
        await self._refresh_tokens.revoke_user_families(child.id, self._clock.now())
        self._audit.record(
            "player.child_login_disabled",
            actor_user_id=owner_id,
            target_type="user",
            target_id=child.id,
        )

    async def _lock_active_owner(self, owner_id: UUID) -> None:
        """Serialises profile writes with erasure of the owner, which takes the same row lock."""
        owner = await self._users.get_for_update(owner_id)
        if owner is None or owner.status is not UserStatus.ACTIVE:
            raise _not_found()

    async def _owned(
        self, owner_id: UUID, player_id: UUID, *, for_update: bool = False
    ) -> PlayerProfile:
        profile = await self._players.get_owned_dependent(
            owner_id, player_id, for_update=for_update
        )
        if profile is None:
            raise _not_found()
        return profile

    async def _view(self, profile: PlayerProfile) -> PlayerView:
        links = await self._players.links_for([profile.id])
        return PlayerView(profile, links.get(profile.id, []))

    async def _ensure_not_duplicate(
        self, owner_id: UUID, display_name: str, birth_date: date, player_id: UUID
    ) -> None:
        if await self._players.has_duplicate(
            owner_id, display_name, birth_date, exclude_player_id=player_id
        ):
            raise DomainError(ErrorCode.DUPLICATE_PLAYER, "A dependent with this name exists.")

    def _check_age(self, birth_date: date) -> None:
        if not MIN_AGE <= age_in_years(birth_date, self._clock.now().date()) <= MAX_AGE:
            raise DomainError(ErrorCode.INVALID_AGE, "Dependents must be 1 to 18 years old.")


def _inherited_source(share_link_id: UUID | None) -> LinkSource:
    """Source of the parent's own link where known, else admin (01.03#4)."""
    return LinkSource.SHARE_LINK if share_link_id else LinkSource.ADMIN


def _new_link(
    trainer_id: UUID, player_id: UUID, now: datetime, share_link_id: UUID | None
) -> TrainerPlayerLink:
    return TrainerPlayerLink(
        id=uuid7(),
        trainer_id=trainer_id,
        player_profile_id=player_id,
        source=_inherited_source(share_link_id),
        share_link_id=share_link_id,
        linked_at=now,
        status=LinkStatus.ACTIVE,
    )


def _not_found() -> DomainError:
    return DomainError(ErrorCode.NOT_FOUND, "Not found.")
