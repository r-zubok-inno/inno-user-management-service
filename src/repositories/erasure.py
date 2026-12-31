from collections.abc import Callable, Sequence
from datetime import date, datetime
from typing import Any, cast
from uuid import UUID

from sqlalchemy import (
    CursorResult,
    and_,
    delete,
    exists,
    func,
    or_,
    select,
    update,
)
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.approvals import IdempotencyKey, PurchaseApproval
from src.models.audit import SHARE_LINK_REDEEMED_ACTION, AuditLog
from src.models.commerce import PaymentMethod
from src.models.enums import ApprovalStatus, AvailabilitySubject, LinkStatus, ShareLinkKind
from src.models.identity import (
    ImpersonationSession,
    OneTimeToken,
    User,
    UserEmailHistory,
    UserErasure,
    UserStatusChange,
)
from src.models.profiles import (
    AvailabilityWindow,
    CoachProfile,
    PlayerProfile,
    ShareLink,
    TrainerPlayerLink,
    TrainerProfile,
)


class ErasureRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def lock_erasures(self) -> None:
        """Erasures run one at a time: each rewrites free text the others write or lock."""
        await self._session.execute(
            select(func.pg_advisory_xact_lock(func.hashtextextended("user_erasure", 0)))
        )

    def add_ledger_row(self, row: UserErasure) -> None:
        self._session.add(row)

    async def is_erased(self, user_id: UUID) -> bool:
        result = await self._session.execute(
            select(exists().where(UserErasure.original_user_id == user_id))
        )
        return bool(result.scalar_one())

    async def unpurged_objects(
        self, attempted_before: datetime, limit: int
    ) -> list[tuple[datetime, UUID]]:
        """`(erased_at, original_user_id)` of erasures with stored objects left.

        Never attempted rows come first, then the longest waiting ones.
        """
        result = await self._session.execute(
            select(UserErasure.erased_at, UserErasure.original_user_id)
            .where(
                UserErasure.objects_purged_at.is_(None),
                or_(
                    UserErasure.last_purge_attempt_at.is_(None),
                    UserErasure.last_purge_attempt_at < attempted_before,
                ),
            )
            .order_by(
                UserErasure.last_purge_attempt_at.asc().nulls_first(),
                UserErasure.erased_at,
                UserErasure.original_user_id,
            )
            .limit(limit)
        )
        return [(row.erased_at, row.original_user_id) for row in result]

    async def record_purge_attempt(self, user_id: UUID, now: datetime) -> None:
        await self._session.execute(
            update(UserErasure)
            .where(UserErasure.original_user_id == user_id)
            .values(last_purge_attempt_at=now)
            .execution_options(synchronize_session=False)
        )

    async def mark_objects_purged(self, user_id: UUID, now: datetime) -> None:
        await self._session.execute(
            update(UserErasure)
            .where(UserErasure.original_user_id == user_id)
            .values(objects_purged_at=now)
            .execution_options(synchronize_session=False)
        )

    async def owned_profiles(self, owner_id: UUID) -> list[PlayerProfile]:
        result = await self._session.execute(
            select(PlayerProfile)
            .where(PlayerProfile.owner_user_id == owner_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        return list(result.scalars())

    async def parent_of_child_login(self, user_id: UUID) -> UUID | None:
        """Owner of the dependent profile this user logs in to, if the user is a child login."""
        result = await self._session.execute(
            select(PlayerProfile.owner_user_id).where(
                PlayerProfile.login_user_id == user_id, PlayerProfile.owner_user_id != user_id
            )
        )
        return result.scalar_one_or_none()

    async def child_login_profiles(self, login_user_id: UUID) -> list[PlayerProfile]:
        """Dependent profiles this user signs in to but does not own."""
        result = await self._session.execute(
            select(PlayerProfile)
            .where(
                PlayerProfile.login_user_id == login_user_id,
                PlayerProfile.owner_user_id != login_user_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        return list(result.scalars())

    async def deactivate_links(self, profile_ids: list[UUID]) -> None:
        await self._session.execute(
            update(TrainerPlayerLink)
            .where(TrainerPlayerLink.player_profile_id.in_(profile_ids))
            .values(status=LinkStatus.INACTIVE)
            .execution_options(synchronize_session=False)
        )

    async def delete_payment_methods(self, user_ids: Sequence[UUID]) -> None:
        await self._session.execute(
            delete(PaymentMethod).where(PaymentMethod.user_id.in_(user_ids))
        )

    async def delete_availability(self, profile_ids: list[UUID], user_ids: list[UUID]) -> None:
        """Weekly schedules of the erased people: players by profile id, coaches by user id."""
        await self._session.execute(
            delete(AvailabilityWindow)
            .where(
                or_(
                    and_(
                        AvailabilityWindow.subject_type == AvailabilitySubject.PLAYER,
                        AvailabilityWindow.subject_id.in_(profile_ids),
                    ),
                    and_(
                        AvailabilityWindow.subject_type == AvailabilitySubject.COACH,
                        AvailabilityWindow.subject_id.in_(user_ids),
                    ),
                )
            )
            .execution_options(synchronize_session=False)
        )

    async def trainer_profile(self, user_id: UUID) -> TrainerProfile | None:
        return await self._session.get(TrainerProfile, user_id)

    async def coach_profiles(self, user_id: UUID) -> list[CoachProfile]:
        result = await self._session.execute(
            select(CoachProfile).where(CoachProfile.user_id == user_id)
        )
        return list(result.scalars())

    async def replace_share_link_email(self, original: str, placeholder: str) -> None:
        """Any tenant's link addressed to the erased person (CITEXT, so case-insensitive)."""
        await self._session.execute(
            update(ShareLink)
            .where(ShareLink.target_email == original)
            .values(target_email=placeholder)
            .execution_options(synchronize_session=False)
        )

    async def earlier_emails(self, user_id: UUID) -> list[str]:
        """Replaced addresses, plus targets of redeemed coach invites (changes before 0011)."""
        replaced = await self._session.execute(
            select(UserEmailHistory.email).where(UserEmailHistory.user_id == user_id)
        )
        invited = await self._session.execute(
            select(ShareLink.target_email)
            .join(AuditLog, AuditLog.target_id == ShareLink.id)
            .where(
                AuditLog.actor_user_id == user_id,
                AuditLog.action == SHARE_LINK_REDEEMED_ACTION,
                ShareLink.kind == ShareLinkKind.COACH_UNIQUE,
            )
        )
        found = [*replaced.scalars(), *invited.scalars()]
        # An invite already rewritten by an earlier erasure is not an address.
        return [email for email in found if email and not email.endswith("@invalid")]

    async def is_email_held_by_others(self, email: str, user_ids: Sequence[UUID]) -> bool:
        result = await self._session.execute(
            select(exists().where(User.email == email, User.id.not_in(user_ids)))
        )
        return bool(result.scalar_one())

    async def cancel_email_changes_to(self, emails: Sequence[str], now: datetime) -> None:
        """Anyone's email change towards these addresses, open or spent."""
        await self._session.execute(
            update(OneTimeToken)
            .where(
                func.lower(OneTimeToken.payload["new_email"].astext).in_(
                    [func.lower(email) for email in emails]
                )
            )
            .values(
                payload=None,
                delivery_ciphertext=None,
                used_at=func.coalesce(OneTimeToken.used_at, now),
            )
            .execution_options(synchronize_session=False)
        )

    async def rewrite_reasons(self, emails: Sequence[str], rewrite: Callable[[str], str]) -> None:
        """Admin free text about anyone may quote an erased address."""
        for model in (UserErasure, UserStatusChange, ImpersonationSession):
            quoted = or_(
                *(func.strpos(func.lower(model.reason), func.lower(email)) > 0 for email in emails)
            )
            rows = await self._session.execute(select(model.id, model.reason).where(quoted))
            for row_id, reason in rows.all():
                if reason is None:  # unreachable: NULL never matches; narrows the type
                    continue
                await self._session.execute(
                    update(model)
                    .where(model.id == row_id)
                    .values(reason=rewrite(reason))
                    .execution_options(synchronize_session=False)
                )

    async def delete_email_history(self, user_ids: Sequence[UUID]) -> None:
        await self._session.execute(
            delete(UserEmailHistory).where(UserEmailHistory.user_id.in_(user_ids))
        )

    async def scrub_reasons(self, user_ids: list[UUID]) -> None:
        """D-10: admin free text about the erased users is removed from mutable tables.

        `audit_log` never holds free text, so these two tables are the only places to scrub.
        `user_erasures.reason` is kept until the D-06 purge, with email addresses redacted by
        `rewrite_reasons`.
        """
        await self._session.execute(
            update(UserStatusChange)
            .where(UserStatusChange.user_id.in_(user_ids))
            .values(reason=None)
            .execution_options(synchronize_session=False)
        )
        await self._session.execute(
            update(ImpersonationSession)
            .where(ImpersonationSession.target_user_id.in_(user_ids))
            .values(reason=None)
            .execution_options(synchronize_session=False)
        )

    async def scrub_approvals(self, user_ids: list[UUID], profile_ids: list[UUID]) -> None:
        """Nothing stays open, no parent free text, and no stored response survives."""
        theirs = or_(
            PurchaseApproval.parent_user_id.in_(user_ids),
            PurchaseApproval.player_profile_id.in_(profile_ids),
        )
        await self._session.execute(
            update(PurchaseApproval)
            .where(theirs, PurchaseApproval.status == ApprovalStatus.PENDING)
            .values(status=ApprovalStatus.EXPIRED)
            .execution_options(synchronize_session=False)
        )
        await self._session.execute(
            update(PurchaseApproval)
            .where(theirs)
            .values(parent_note=None)
            .execution_options(synchronize_session=False)
        )
        await self._session.execute(
            delete(IdempotencyKey)
            .where(
                or_(
                    IdempotencyKey.principal_id.in_(user_ids),
                    # A parent's stored response about this player carries the note.
                    IdempotencyKey.response_body["player_profile_id"].astext.in_(
                        [str(profile_id) for profile_id in profile_ids]
                    ),
                )
            )
            .execution_options(synchronize_session=False)
        )

    async def purge_tokens(self, user_ids: list[UUID], now: datetime) -> None:
        await self._session.execute(
            update(OneTimeToken)
            .where(OneTimeToken.user_id.in_(user_ids))
            .values(
                payload=None,
                delivery_ciphertext=None,
                used_at=func.coalesce(OneTimeToken.used_at, now),
            )
            .execution_options(synchronize_session=False)
        )

    async def delete_past_retention(self, today: date, limit: int) -> int:
        """Delete up to `limit` rows with `legal_retention_until < today`; returns the count.

        A row whose objects were never purged stays: it is the only record of those files.
        """
        due_ids = (
            select(UserErasure.id)
            .where(
                UserErasure.legal_retention_until < today,
                UserErasure.objects_purged_at.is_not(None),
            )
            .limit(limit)
        )
        result = await self._session.execute(
            delete(UserErasure)
            .where(UserErasure.id.in_(due_ids))
            .execution_options(synchronize_session=False)
        )
        return cast("CursorResult[Any]", result).rowcount

    async def count_unpurged_past_retention(self, today: date) -> int:
        result = await self._session.execute(
            select(func.count())
            .select_from(UserErasure)
            .where(
                UserErasure.legal_retention_until < today,
                UserErasure.objects_purged_at.is_(None),
            )
        )
        return result.scalar_one()
