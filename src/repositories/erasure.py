from datetime import date, datetime
from typing import Any, cast
from uuid import UUID

from sqlalchemy import CursorResult, and_, delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.approvals import IdempotencyKey, PurchaseApproval
from src.models.enums import ApprovalStatus, AvailabilitySubject, LinkStatus
from src.models.identity import ImpersonationSession, OneTimeToken, UserErasure, UserStatusChange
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

    def add_ledger_row(self, row: UserErasure) -> None:
        self._session.add(row)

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

    async def deactivate_links(self, profile_ids: list[UUID]) -> None:
        await self._session.execute(
            update(TrainerPlayerLink)
            .where(TrainerPlayerLink.player_profile_id.in_(profile_ids))
            .values(status=LinkStatus.INACTIVE)
            .execution_options(synchronize_session=False)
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

    async def scrub_reasons(self, user_ids: list[UUID]) -> None:
        """D-10: admin free text about the erased users is removed from mutable tables.

        `audit_log` never holds free text, so these two tables are the only places to scrub.
        `user_erasures.reason` is the erasure justification, kept until the D-06 purge.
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

    async def scrub_approvals(self, user_ids: list[UUID]) -> None:
        """Nothing stays open, no parent free text, and no stored response survives."""
        theirs = PurchaseApproval.parent_user_id.in_(user_ids)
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
            .where(IdempotencyKey.principal_id.in_(user_ids))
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
        """Delete up to `limit` rows with `legal_retention_until < today`; returns the count."""
        due_ids = (
            select(UserErasure.id).where(UserErasure.legal_retention_until < today).limit(limit)
        )
        result = await self._session.execute(
            delete(UserErasure)
            .where(UserErasure.id.in_(due_ids))
            .execution_options(synchronize_session=False)
        )
        return cast("CursorResult[Any]", result).rowcount
