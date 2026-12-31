from datetime import datetime
from uuid import UUID

from sqlalchemy import and_, exists, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.pagination import PageRequest
from src.models.approvals import PurchaseApproval
from src.models.enums import ApprovalStatus, UserStatus
from src.models.identity import User
from src.repositories.keyset import keyset_after


class ApprovalRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    def add(self, approval: PurchaseApproval) -> None:
        self._session.add(approval)

    async def flush(self) -> None:
        await self._session.flush()

    async def get(self, approval_id: UUID) -> PurchaseApproval | None:
        return await self._session.get(PurchaseApproval, approval_id)

    async def get_for_update(self, parent_id: UUID, approval_id: UUID) -> PurchaseApproval | None:
        """Scoped to the parent: another parent's row does not exist."""
        result = await self._session.execute(
            select(PurchaseApproval)
            .where(
                PurchaseApproval.id == approval_id,
                PurchaseApproval.parent_user_id == parent_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        return result.scalar_one_or_none()

    async def find_pending(
        self, player_id: UUID, subject_type: str, subject_id: UUID
    ) -> PurchaseApproval | None:
        result = await self._session.execute(
            select(PurchaseApproval)
            .where(
                PurchaseApproval.player_profile_id == player_id,
                PurchaseApproval.subject_type == subject_type,
                PurchaseApproval.subject_id == subject_id,
                PurchaseApproval.status == ApprovalStatus.PENDING,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        return result.scalar_one_or_none()

    async def list_for_parent(
        self, parent_id: UUID, status: ApprovalStatus, page: PageRequest, *, now: datetime
    ) -> list[PurchaseApproval]:
        """One expiry predicate for read and write paths (TASK-002 R-03)."""
        pending = PurchaseApproval.status == ApprovalStatus.PENDING
        unconfirmed = PurchaseApproval.charge_unconfirmed_at.is_not(None)
        match status:
            case ApprovalStatus.PENDING:
                # Hidden, not deleted: reactivating the trainer shows the request again.
                trainer_is_active = exists().where(
                    User.id == PurchaseApproval.trainer_id, User.status == UserStatus.ACTIVE
                )
                # An unconfirmed charge never expires, so its parent must always see it.
                condition = and_(
                    pending,
                    or_(unconfirmed, and_(PurchaseApproval.expires_at > now, trainer_is_active)),
                )
            case ApprovalStatus.EXPIRED:
                condition = or_(
                    PurchaseApproval.status == ApprovalStatus.EXPIRED,
                    and_(pending, PurchaseApproval.expires_at <= now, ~unconfirmed),
                )
            case _:
                condition = PurchaseApproval.status == status
        result = await self._session.execute(
            select(PurchaseApproval)
            .where(
                PurchaseApproval.parent_user_id == parent_id,
                condition,
                keyset_after(PurchaseApproval.created_at, PurchaseApproval.id, page.after),
            )
            .order_by(PurchaseApproval.created_at, PurchaseApproval.id)
            .limit(page.fetch_size)
        )
        return list(result.scalars())

    async def expire_due(self, now: datetime, limit: int) -> list[UUID]:
        """SKIP LOCKED: never waits on an approve that holds the row."""
        due = (
            select(PurchaseApproval.id)
            .where(
                PurchaseApproval.status == ApprovalStatus.PENDING,
                PurchaseApproval.expires_at <= now,
                PurchaseApproval.charge_unconfirmed_at.is_(None),
            )
            .order_by(PurchaseApproval.expires_at)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        result = await self._session.execute(
            update(PurchaseApproval)
            .where(PurchaseApproval.id.in_(due))
            .values(status=ApprovalStatus.EXPIRED)
            .returning(PurchaseApproval.id)
            .execution_options(synchronize_session=False)
        )
        return list(result.scalars())
