"""Parent purchase approvals (FR-035, BR-009)."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal
from uuid import UUID, uuid7

from src.core.errors import DomainError, ErrorCode
from src.core.ports import Clock, JobName, JobQueue, PurchaseGateway
from src.db.session import UnitOfWork
from src.models.approvals import PurchaseApproval
from src.models.enums import ApprovalStatus, LinkStatus, UserStatus
from src.repositories.approvals import ApprovalRepository
from src.repositories.idempotency import IdempotencyRepository
from src.repositories.players import PlayerRepository
from src.repositories.users import UserRepository
from src.services.audit import AuditService

APPROVAL_TTL = timedelta(hours=48)  # BR-009


@dataclass(frozen=True)
class NewPurchase:
    trainer_id: UUID
    subject_type: str
    subject_id: UUID
    amount_cents: int | None = None
    token_amount: int | None = None


@dataclass(frozen=True)
class ApprovalView:
    id: UUID
    player_profile_id: UUID
    trainer_id: UUID
    subject_type: str
    subject_id: UUID
    amount_cents: int | None
    currency: Literal["USD"] | None
    token_amount: int | None
    status: ApprovalStatus
    requested_at: datetime
    expires_at: datetime
    responded_at: datetime | None
    parent_note: str | None


class ApprovalService:
    def __init__(
        self,
        *,
        uow: UnitOfWork,
        queue: JobQueue,
        approvals: ApprovalRepository,
        idempotency: IdempotencyRepository,
        users: UserRepository,
        players: PlayerRepository,
        purchases: PurchaseGateway,
        audit: AuditService,
        clock: Clock,
    ) -> None:
        self._uow = uow
        self._queue = queue
        self._approvals = approvals
        self._idempotency = idempotency
        self._users = users
        self._players = players
        self._purchases = purchases
        self._audit = audit
        self._clock = clock

    async def request(self, child_user_id: UUID, purchase: NewPurchase) -> ApprovalView | None:
        """Called by Epic-02/05 for a purchase made by a child (they answer 202).

        None means no approval is needed and the caller may charge.
        """
        if (purchase.amount_cents is None) == (purchase.token_amount is None):
            raise ValueError("exactly one of amount_cents and token_amount is required")
        async with self._uow.begin():
            found = await self._players.child_profile(child_user_id)
            if found is None:
                raise _not_found()
            # Parent row first: the same lock order as erasure and decisions.
            await self._lock_active_parent(found.owner_user_id)
            profile = await self._players.get_owned_dependent(
                found.owner_user_id, found.id, for_update=True
            )
            if profile is None:
                raise _not_found()
            if purchase.amount_cents is None and not profile.token_spend_requires_approval:
                return None
            if not await self._is_linked(profile.id, purchase.trainer_id):
                raise _not_found()
            now = self._clock.now()
            existing = await self._approvals.find_pending(
                profile.id, purchase.subject_type, purchase.subject_id
            )
            if existing is not None:
                if existing.expires_at > now:
                    return _to_view(existing, now)
                self._expire(existing, actor_user_id=child_user_id)
                await self._approvals.flush()  # frees the partial unique index
            approval = PurchaseApproval(
                id=uuid7(),
                player_profile_id=profile.id,
                parent_user_id=profile.owner_user_id,
                trainer_id=purchase.trainer_id,
                subject_type=purchase.subject_type,
                subject_id=purchase.subject_id,
                amount_cents=purchase.amount_cents,
                token_amount=purchase.token_amount,
                status=ApprovalStatus.PENDING,
                requested_at=now,
                expires_at=now + APPROVAL_TTL,
            )
            self._approvals.add(approval)
            self._queue.enqueue_after_commit(
                JobName.NOTIFY_PARENT_APPROVAL_REQUEST,
                job_id=f"{JobName.NOTIFY_PARENT_APPROVAL_REQUEST.value}:{approval.id}",
                approval_id=str(approval.id),
            )
            return _to_view(approval, now)

    async def _lock_active_parent(self, parent_id: UUID) -> None:
        parent = await self._users.get_for_update(parent_id)
        if parent is None or parent.status is not UserStatus.ACTIVE:
            raise _not_found()

    async def _is_linked(self, player_id: UUID, trainer_id: UUID) -> bool:
        """Trainer row FOR SHARE: deactivation and erasure wait for this transaction."""
        if not await self._users.lock_active_trainer_for_share(trainer_id):
            return False
        link = await self._players.get_link(trainer_id, player_id, for_update=True)
        return link is not None and link.status is LinkStatus.ACTIVE

    def _expire(self, approval: PurchaseApproval, *, actor_user_id: UUID) -> None:
        approval.status = ApprovalStatus.EXPIRED
        self._audit.record(
            "approval.expired",
            actor_user_id=actor_user_id,
            target_type="purchase_approval",
            target_id=approval.id,
            metadata={"trigger": "lazy"},
        )


def effective_status(approval: PurchaseApproval, now: datetime) -> ApprovalStatus:
    """A list never shows `pending` for a row that approve would reject (R-03)."""
    if approval.status is ApprovalStatus.PENDING and approval.expires_at <= now:
        return ApprovalStatus.EXPIRED
    return approval.status


def _to_view(approval: PurchaseApproval, now: datetime) -> ApprovalView:
    return ApprovalView(
        id=approval.id,
        player_profile_id=approval.player_profile_id,
        trainer_id=approval.trainer_id,
        subject_type=approval.subject_type,
        subject_id=approval.subject_id,
        amount_cents=approval.amount_cents,
        currency="USD" if approval.amount_cents is not None else None,
        token_amount=approval.token_amount,
        status=effective_status(approval, now),
        requested_at=approval.requested_at,
        expires_at=approval.expires_at,
        responded_at=approval.responded_at,
        parent_note=approval.parent_note,
    )


def _not_found() -> DomainError:
    return DomainError(ErrorCode.NOT_FOUND, "Not found.")
