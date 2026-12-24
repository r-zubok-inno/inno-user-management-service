"""Parent purchase approvals (FR-035, BR-009)."""

from asyncio import timeout
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from hashlib import sha256
from http import HTTPStatus
from json import dumps
from typing import Literal
from uuid import UUID, uuid7

from src.core.context import RequestContext
from src.core.errors import DomainError, ErrorCode
from src.core.pagination import Cursor, PageRequest, build_page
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
_GATEWAY_TIMEOUT_SECONDS = 5.0  # the parent row is locked while the gateway runs
_ACTIONS = {ApprovalStatus.APPROVED: "approve", ApprovalStatus.DENIED: "deny"}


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

    async def list_approvals(
        self, parent_id: UUID, status: ApprovalStatus, page: PageRequest
    ) -> tuple[list[ApprovalView], str | None]:
        now = self._clock.now()
        async with self._uow.begin():
            rows = await self._approvals.list_for_parent(parent_id, status, page, now=now)
        items, next_cursor = build_page(
            rows, page.limit, key=lambda row: Cursor(row.created_at, row.id)
        )
        return [_to_view(row, now) for row in items], next_cursor

    async def approve(
        self,
        parent_id: UUID,
        approval_id: UUID,
        *,
        idempotency_key: str,
        act_user_id: UUID | None = None,
        ctx: RequestContext | None = None,
    ) -> ApprovalView:
        return await self._decide(
            parent_id,
            approval_id,
            ApprovalStatus.APPROVED,
            None,
            idempotency_key,
            act_user_id,
            ctx,
        )

    async def deny(
        self,
        parent_id: UUID,
        approval_id: UUID,
        *,
        parent_note: str | None,
        idempotency_key: str,
        act_user_id: UUID | None = None,
        ctx: RequestContext | None = None,
    ) -> ApprovalView:
        return await self._decide(
            parent_id,
            approval_id,
            ApprovalStatus.DENIED,
            parent_note,
            idempotency_key,
            act_user_id,
            ctx,
        )

    async def _decide(
        self,
        parent_id: UUID,
        approval_id: UUID,
        decision: ApprovalStatus,
        parent_note: str | None,
        key: str,
        act_user_id: UUID | None,
        ctx: RequestContext | None,
    ) -> ApprovalView:
        endpoint = f"POST /me/approvals/{approval_id}/{_ACTIONS[decision]}"
        request_hash = sha256(dumps([endpoint, parent_note]).encode()).hexdigest()
        # Commit-then-raise (R-03): raising inside the block would undo the lazy expiry.
        async with self._uow.begin():
            view = await self._apply(
                parent_id,
                approval_id,
                decision,
                parent_note,
                key,
                endpoint,
                request_hash,
                act_user_id,
                ctx,
            )
        if view is None:
            raise DomainError(ErrorCode.APPROVAL_NOT_PENDING, "This request is no longer pending.")
        return view

    async def _apply(
        self,
        parent_id: UUID,
        approval_id: UUID,
        decision: ApprovalStatus,
        parent_note: str | None,
        key: str,
        endpoint: str,
        request_hash: str,
        act_user_id: UUID | None,
        ctx: RequestContext | None,
    ) -> ApprovalView | None:
        """None: the row is no longer pending."""
        await self._lock_active_parent(parent_id)
        now = self._clock.now()
        previous = await self._idempotency.reserve(parent_id, key, endpoint, request_hash, now=now)
        if previous is not None:
            if previous.request_hash != request_hash or previous.response_body is None:
                raise DomainError(
                    ErrorCode.IDEMPOTENCY_KEY_REUSED,
                    "Idempotency-Key was used for another request.",
                )
            return from_payload(previous.response_body)
        approval = await self._approvals.get_for_update(parent_id, approval_id)
        if approval is None:
            raise _not_found()  # rollback also removes the reservation
        if effective_status(approval, now) is not ApprovalStatus.PENDING:
            if approval.status is ApprovalStatus.PENDING:
                self._expire(approval, actor_user_id=parent_id, act_user_id=act_user_id, ctx=ctx)
            await self._idempotency.release(parent_id, key)
            return None
        if decision is ApprovalStatus.APPROVED:
            await self._complete_purchase(approval)
        else:
            approval.parent_note = parent_note
            self._queue.enqueue_after_commit(
                JobName.NOTIFY_CHILD_DECISION,
                job_id=f"{JobName.NOTIFY_CHILD_DECISION.value}:{approval.id}",
                approval_id=str(approval.id),
            )
        approval.status = decision
        approval.responded_at = now
        self._audit.record(
            f"approval.{decision.value}",
            actor_user_id=parent_id,
            act_user_id=act_user_id,
            target_type="purchase_approval",
            target_id=approval.id,
            ctx=ctx,
        )
        view = _to_view(approval, now)
        await self._idempotency.complete(
            parent_id, key, status=HTTPStatus.OK.value, body=to_payload(view)
        )
        return view

    async def _complete_purchase(self, approval: PurchaseApproval) -> None:
        profile = await self._players.get_owned_dependent(
            approval.parent_user_id, approval.player_profile_id
        )
        if profile is None or not await self._is_linked(profile.id, approval.trainer_id):
            raise DomainError(
                ErrorCode.INVALID_STATE_TRANSITION, "The player is no longer with this trainer."
            )
        try:
            async with timeout(_GATEWAY_TIMEOUT_SECONDS):
                await self._purchases.complete(
                    approval_id=approval.id,
                    subject_type=approval.subject_type,
                    subject_id=approval.subject_id,
                    amount_cents=approval.amount_cents,
                    token_amount=approval.token_amount,
                )
        except TimeoutError as exc:
            raise DomainError(ErrorCode.NOT_AVAILABLE, "Purchase service did not respond.") from exc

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

    def _expire(
        self,
        approval: PurchaseApproval,
        *,
        actor_user_id: UUID,
        act_user_id: UUID | None = None,
        ctx: RequestContext | None = None,
    ) -> None:
        approval.status = ApprovalStatus.EXPIRED
        self._audit.record(
            "approval.expired",
            actor_user_id=actor_user_id,
            act_user_id=act_user_id,
            target_type="purchase_approval",
            target_id=approval.id,
            metadata={"trigger": "lazy"},
            ctx=ctx,
        )


def effective_status(approval: PurchaseApproval, now: datetime) -> ApprovalStatus:
    """A list never shows `pending` for a row that approve would reject (R-03)."""
    if approval.status is ApprovalStatus.PENDING and approval.expires_at <= now:
        return ApprovalStatus.EXPIRED
    return approval.status


def to_payload(view: ApprovalView) -> dict[str, str | int | None]:
    """Flat JSON form kept for idempotent replay."""
    return {
        "id": str(view.id),
        "player_profile_id": str(view.player_profile_id),
        "trainer_id": str(view.trainer_id),
        "subject_type": view.subject_type,
        "subject_id": str(view.subject_id),
        "amount_cents": view.amount_cents,
        "currency": view.currency,
        "token_amount": view.token_amount,
        "status": view.status.value,
        "requested_at": view.requested_at.isoformat(),
        "expires_at": view.expires_at.isoformat(),
        "responded_at": view.responded_at.isoformat() if view.responded_at else None,
        "parent_note": view.parent_note,
    }


def from_payload(payload: Mapping[str, str | int | None]) -> ApprovalView:
    responded_at = payload["responded_at"]
    amount_cents = payload["amount_cents"]
    token_amount = payload["token_amount"]
    parent_note = payload["parent_note"]
    return ApprovalView(
        id=UUID(str(payload["id"])),
        player_profile_id=UUID(str(payload["player_profile_id"])),
        trainer_id=UUID(str(payload["trainer_id"])),
        subject_type=str(payload["subject_type"]),
        subject_id=UUID(str(payload["subject_id"])),
        amount_cents=None if amount_cents is None else int(amount_cents),
        currency=None if payload["currency"] is None else "USD",
        token_amount=None if token_amount is None else int(token_amount),
        status=ApprovalStatus(str(payload["status"])),
        requested_at=datetime.fromisoformat(str(payload["requested_at"])),
        expires_at=datetime.fromisoformat(str(payload["expires_at"])),
        responded_at=None if responded_at is None else datetime.fromisoformat(str(responded_at)),
        parent_note=None if parent_note is None else str(parent_note),
    )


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
