from collections.abc import Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import NoReturn
from uuid import UUID, uuid7

from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError
from structlog import get_logger

from src.core.context import RequestContext
from src.core.errors import DomainError, ErrorCode, ErrorDetailData
from src.core.ports import CampSubmissionReader, Clock, JobName, JobQueue
from src.core.rate_limit import SHARE_BLOCKED_NOTICE_PER_CHILD, RateLimiter
from src.core.security import PasswordHasher
from src.db.session import UnitOfWork
from src.models.enums import (
    LinkSource,
    LinkStatus,
    OneTimeTokenPurpose,
    Role,
    ShareLinkEventKind,
    ShareLinkKind,
    UserStatus,
)
from src.models.identity import Profile, User
from src.models.profiles import (
    CoachProfile,
    PlayerProfile,
    ShareLink,
    ShareLinkEvent,
    TrainerPlayerLink,
)
from src.repositories.coaches import CoachRepository
from src.repositories.players import PlayerRepository
from src.repositories.share_links import ShareLinkRepository
from src.repositories.users import UserRepository
from src.services.audit import AuditService
from src.services.auth import AuthResult
from src.services.principal_cache import PrincipalCache, invalidate_after_commit
from src.services.sessions import SessionService
from src.services.share_links import is_code_shaped
from src.services.token_issuer import OneTimeTokenIssuer

_logger = get_logger(__name__)
_AUDIT_REDEEMED = "share_link.redeemed"
_REDEEMER_ROLES = frozenset((Role.PLAYER, Role.COACH))


@dataclass(frozen=True)
class NewAccount:
    email: str
    password: str
    first_name: str
    last_name: str
    phone: str | None
    timezone: str
    player_profile_ids: Sequence[UUID] = ()


@dataclass(frozen=True)
class Redemption:
    trainer_id: UUID
    linked_player_profile_ids: list[UUID]  # created or reactivated by this call
    already_linked: bool


class RegistrationService:
    """Share-link redemption for new and existing accounts (FR-030)."""

    def __init__(
        self,
        *,
        uow: UnitOfWork,
        queue: JobQueue,
        users: UserRepository,
        links: ShareLinkRepository,
        players: PlayerRepository,
        coaches: CoachRepository,
        sessions: SessionService,
        hasher: PasswordHasher,
        issuer: OneTimeTokenIssuer,
        audit: AuditService,
        limiter: RateLimiter,
        principal_cache: PrincipalCache,
        clock: Clock,
        camps: CampSubmissionReader,
        verify_ttl: timedelta,
    ) -> None:
        self._uow = uow
        self._queue = queue
        self._users = users
        self._links = links
        self._players = players
        self._coaches = coaches
        self._sessions = sessions
        self._hasher = hasher
        self._issuer = issuer
        self._audit = audit
        self._limiter = limiter
        self._cache = principal_cache
        self._clock = clock
        self._camps = camps
        self._verify_ttl = verify_ttl

    async def register(self, code: str, account: NewAccount, ctx: RequestContext) -> AuthResult:
        _require_code_shape(code)
        # Policy and hashing run outside any transaction (CPU bound).
        await self._hasher.validate_policy(
            account.password,
            user_inputs=[account.email, account.first_name, account.last_name],
        )
        password_hash = await self._hasher.hash(account.password)
        try:
            async with self._uow.begin():
                return await self._create_account(code, account, password_hash, ctx)
        except DomainError as exc:
            if exc.code is ErrorCode.EMAIL_TAKEN:  # lost the race on uq_users_email
                raise _account_exists() from exc
            raise

    async def register_from_camp(self, submission_id: UUID) -> NoReturn:
        """FR-031 is not built (P4-D9): refuses even when the reader accepts the submission."""
        await self._camps.ensure_readable(submission_id)
        raise DomainError(ErrorCode.NOT_AVAILABLE, "Camp registration is not available yet.")

    async def redeem(
        self,
        code: str,
        *,
        user_id: UUID,
        player_profile_ids: Sequence[UUID],
        ctx: RequestContext,
        act_user_id: UUID | None = None,
    ) -> Redemption:
        """Existing account. Idempotent: a repeat changes nothing and does not count as a use."""
        _require_code_shape(code)
        affected: list[UUID] = [user_id]
        try:
            async with self._uow.begin():
                user = await self._users.get_for_update(user_id)
                if user is None or user.status is not UserStatus.ACTIVE:
                    raise DomainError(ErrorCode.UNAUTHENTICATED, "Authentication required.")
                # Before the verification check: a child without a mailbox is never verified.
                if await self._players.is_child_login(user_id):
                    raise DomainError(
                        ErrorCode.CHILD_CANNOT_REDEEM, "Ask your parent to use this link."
                    )
                if not user.is_email_verified:
                    raise DomainError(ErrorCode.EMAIL_NOT_VERIFIED, "Verify your email first.")
                # Before the link lock: a trainer holding their own row would deadlock with another.
                if user.role not in _REDEEMER_ROLES:
                    raise _wrong_link_kind()
                link = await self._lock_link(code)
                match (user.role, link.kind):
                    case (Role.PLAYER, ShareLinkKind.PLAYER_STATIC):
                        profiles = await self._profiles_to_link(user, player_profile_ids)
                        linked = [p.id for p in profiles if await self._link_profile(link, p.id)]
                        affected += [p.login_user_id for p in profiles if p.login_user_id]
                        changed = bool(linked)
                    case (Role.COACH, ShareLinkKind.COACH_UNIQUE):
                        if player_profile_ids:
                            raise DomainError(
                                ErrorCode.VALIDATION_ERROR, "Coaches cannot link player profiles."
                            )
                        _require_target(link, user.email)
                        linked = []
                        changed = await self._join_as_coach(link, user.id)
                    case _:
                        raise _wrong_link_kind()
                if changed:
                    await self._record_redemption(link, user.id, ctx, act_user_id=act_user_id)
        except DomainError as exc:
            # Not under impersonation: the child did not make that attempt.
            if exc.code is ErrorCode.CHILD_CANNOT_REDEEM and act_user_id is None:
                await self._notify_parent_of_blocked_link(code, user_id)
            raise
        if changed:
            for affected_id in affected:
                await invalidate_after_commit(
                    self._cache.invalidate(affected_id), user_count=1, trainer_id=link.trainer_id
                )
        return Redemption(link.trainer_id, linked, not changed)

    async def _create_account(
        self, code: str, account: NewAccount, password_hash: str, ctx: RequestContext
    ) -> AuthResult:
        link = await self._read_link(code)
        coach = link.kind is ShareLinkKind.COACH_UNIQUE
        if coach:
            _require_target(link, account.email)  # before the lookup: no account oracle
        if await self._users.find_by_email(account.email) is not None:
            raise _account_exists()
        if account.player_profile_ids:
            raise _not_found()  # a new account owns no dependents yet
        now = self._clock.now()
        # Server defaults are set here too: reading an unloaded one would need implicit async IO.
        user = User(
            id=uuid7(),
            email=account.email,
            password_hash=password_hash,
            role=Role.COACH if coach else Role.PLAYER,
            status=UserStatus.ACTIVE,
            is_email_verified=False,
            must_change_password=False,
            last_login_at=now,
        )
        await self._users.add(
            user,
            Profile(
                user_id=user.id,
                first_name=account.first_name,
                last_name=account.last_name,
                phone=account.phone,
                timezone=account.timezone,
            ),
        )
        if coach:
            await self._join_as_coach(link, user.id)
        else:
            own = await self._new_own_profile(user.id, f"{account.first_name} {account.last_name}")
            await self._link_profile(link, own.id)
        await self._issuer.issue(
            user.id,
            OneTimeTokenPurpose.EMAIL_VERIFY,
            self._verify_ttl,
            JobName.SEND_VERIFICATION_EMAIL,
        )
        self._queue.enqueue_after_commit(
            JobName.SEND_WELCOME_EMAIL,
            job_id=f"{JobName.SEND_WELCOME_EMAIL.value}:{user.id}",
            user_id=str(user.id),
        )
        tokens = await self._sessions.issue_pair(user, trainer_id=link.trainer_id, ctx=ctx)
        await self._record_redemption(link, user.id, ctx)
        return AuthResult(user, tokens)

    async def _notify_parent_of_blocked_link(self, code: str, child_user_id: UUID) -> None:
        """Best effort and throttled: the child must not be able to flood the parent."""
        try:
            # A second transaction: the refusal rolled the first one back, with its queued jobs.
            async with self._uow.begin():
                found = await self._links.find_redeemable(code, now=self._clock.now())
                # A parent can only use a player link for the child.
                if found is None or found.link.kind is not ShareLinkKind.PLAYER_STATIC:
                    return
                # After the lookup: a code that leads to no notice must not use up the slot.
                await self._limiter.hit(SHARE_BLOCKED_NOTICE_PER_CHILD, str(child_user_id))
                self._queue.enqueue_after_commit(
                    JobName.NOTIFY_PARENT_SHARE_LINK_BLOCKED,
                    job_id=f"{JobName.NOTIFY_PARENT_SHARE_LINK_BLOCKED.value}:{child_user_id}",
                    child_user_id=str(child_user_id),
                )
        except DomainError:  # throttled
            return
        except RedisError, SQLAlchemyError, OSError:
            # The caller must still get the 403. asyncpg connect errors surface as OSError.
            _logger.warning(
                "share_link.notice_skipped", child_user_id=str(child_user_id), exc_info=True
            )

    async def _read_link(self, code: str) -> ShareLink:
        """For a new account: every signup of a trainer shares one static link row.

        It is not locked here; `claim_use` locks it last and re-checks it. A coach invite is
        single use with one invitee, so it keeps the early lock.
        """
        await self._lock_trainer(code)
        found = await self._links.find_redeemable(code, now=self._clock.now())
        if found is None:
            raise _invalid_link()
        if found.link.kind is ShareLinkKind.PLAYER_STATIC:
            return found.link
        link = await self._links.lock_redeemable(code, now=self._clock.now())
        if link is None:
            raise _invalid_link()
        return link

    async def _lock_trainer(self, code: str) -> None:
        trainer_id = await self._links.find_trainer_id(code)
        if trainer_id is None or not await self._users.lock_active_trainer_for_share(trainer_id):
            raise _invalid_link()

    async def _lock_link(self, code: str) -> ShareLink:
        """Trainer row first (TASK-002 R-02), then the link row."""
        await self._lock_trainer(code)
        link = await self._links.lock_redeemable(code, now=self._clock.now())
        if link is None:
            raise _invalid_link()
        return link

    async def _profiles_to_link(
        self, user: User, player_profile_ids: Sequence[UUID]
    ) -> list[PlayerProfile]:
        """Exactly the listed profiles (01.02#5); without dependents, the own profile."""
        if not player_profile_ids:
            if await self._players.has_dependents(user.id):
                raise DomainError(
                    ErrorCode.VALIDATION_ERROR,
                    "Request validation failed.",
                    details=[ErrorDetailData("player_profile_ids", "Field required", "missing")],
                )
            return [await self._ensure_own_profile(user)]
        profiles: list[PlayerProfile] = []
        for player_id in dict.fromkeys(player_profile_ids):
            profile = await self._players.get_owned_profile(user.id, player_id)
            if profile is None:
                raise _not_found()
            profiles.append(profile)
        return profiles

    async def _ensure_own_profile(self, user: User) -> PlayerProfile:
        own = await self._players.own_profile(user.id)
        if own is not None:
            return own
        profile = await self._users.get_profile(user.id)
        if profile is None:
            raise _not_found()
        return await self._new_own_profile(user.id, f"{profile.first_name} {profile.last_name}")

    async def _new_own_profile(self, user_id: UUID, display_name: str) -> PlayerProfile:
        profile = PlayerProfile(
            id=uuid7(),
            owner_user_id=user_id,
            display_name=display_name[:100],  # column width; first + last can reach 201
            is_dependent=False,
        )
        self._players.add(profile)
        await self._players.flush()
        return profile

    async def _link_profile(self, share_link: ShareLink, player_id: UUID) -> bool:
        """True when a link was created or reactivated."""
        now = self._clock.now()
        link = await self._players.get_link(share_link.trainer_id, player_id, for_update=True)
        if link is None:
            self._players.add_link(
                TrainerPlayerLink(
                    id=uuid7(),
                    trainer_id=share_link.trainer_id,
                    player_profile_id=player_id,
                    source=LinkSource.SHARE_LINK,
                    share_link_id=share_link.id,
                    linked_at=now,
                    status=LinkStatus.ACTIVE,
                )
            )
            return True
        if link.status is LinkStatus.ACTIVE:
            return False
        link.status = LinkStatus.ACTIVE
        link.source = LinkSource.SHARE_LINK
        link.share_link_id = share_link.id
        link.linked_at = now
        return True

    async def _join_as_coach(self, link: ShareLink, user_id: UUID) -> bool:
        """False when already this trainer's coach. No automatic move between trainers (P2-D3)."""
        current = await self._coaches.get_active_by_user(user_id, for_update=True)
        if current is not None:
            if current.trainer_id == link.trainer_id:
                return False
            # Shown to the coach only; an inviting trainer must not learn this.
            business_name = await self._coaches.business_name_of(current.trainer_id)
            raise DomainError(
                ErrorCode.COACH_ALREADY_ASSIGNED,
                "Coach is already active under a trainer.",
                details={
                    "trainer_id": str(current.trainer_id),
                    "trainer_business_name": business_name or "",
                },
            )
        self._coaches.add(CoachProfile(id=uuid7(), user_id=user_id, trainer_id=link.trainer_id))
        return True

    async def _record_redemption(
        self,
        link: ShareLink,
        user_id: UUID,
        ctx: RequestContext,
        *,
        act_user_id: UUID | None = None,
    ) -> None:
        now = self._clock.now()
        self._links.add_event(
            ShareLinkEvent(
                id=uuid7(),
                share_link_id=link.id,
                kind=ShareLinkEventKind.REGISTERED,
                occurred_at=now,
                ua_hash=ctx.ua_hash,
                ip_hash=ctx.ip_hash,
            )
        )
        # Events carry no user id, so the audit row is the only trace of who redeemed.
        self._audit.record(
            _AUDIT_REDEEMED,
            actor_user_id=user_id,
            act_user_id=act_user_id,
            target_type="share_link",
            target_id=link.id,
            metadata={"trainer_id": str(link.trainer_id)},
            ctx=ctx,
        )
        # Last: the update flushes the rows above, then holds the link row only until commit.
        if not await self._links.claim_use(link.id, now=now):
            raise _invalid_link()


def _require_code_shape(code: str) -> None:
    if not is_code_shaped(code):
        raise _invalid_link()


def _require_target(link: ShareLink, email: str) -> None:
    if (link.target_email or "").casefold() != email.casefold():
        raise DomainError(ErrorCode.LINK_EMAIL_MISMATCH, "This invitation is for another email.")


def _account_exists() -> DomainError:
    return DomainError(
        ErrorCode.ACCOUNT_EXISTS,
        "An account with this email exists. Sign in, then open the link again.",
        details={"action": "login_then_redeem"},
    )


def _invalid_link() -> DomainError:
    return DomainError(ErrorCode.SHARE_LINK_INVALID, "This link is not valid.")


def _wrong_link_kind() -> DomainError:
    return DomainError(ErrorCode.WRONG_LINK_KIND, "This link is for a different account type.")


def _not_found() -> DomainError:
    return DomainError(ErrorCode.NOT_FOUND, "Not found.")
