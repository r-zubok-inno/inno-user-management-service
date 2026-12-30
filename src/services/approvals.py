"""Parent purchase approvals (FR-035, BR-009)."""

from asyncio import timeout
from collections.abc import Awaitable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from hashlib import sha256
from http import HTTPStatus
from json import dumps
from typing import Literal
from uuid import UUID, uuid7

from structlog import get_logger

from src.core.context import RequestContext
from src.core.errors import DomainError, ErrorCode
from src.core.pagination import Cursor, PageRequest, build_page
from src.core.ports import (
    ChargeState,
    Clock,
    JobName,
    JobQueue,
    PurchaseGateway,
    PurchaseNotChargedError,
)
from src.db.session import UnitOfWork
from src.models.approvals import PurchaseApproval
from src.models.enums import ApprovalStatus, LinkStatus, UserStatus
from src.models.identity import User
from src.repositories.approvals import ApprovalRepository
from src.repositories.idempotency import IdempotencyRepository
from src.repositories.players import PlayerRepository
from src.repositories.users import UserRepository
from src.services.audit import AuditService

APPROVAL_TTL = timedelta(hours=48)  # BR-009
_GATEWAY_TIMEOUT_SECONDS = 5.0  # the parent row is locked while the gateway runs
_ACTIONS = {ApprovalStatus.APPROVED: "approve", ApprovalStatus.DENIED: "deny"}
_log = get_logger(__name__)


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
            parent = await self._lock_active_parent(found.owner_user_id)
            profile = await self._players.get_owned_dependent(
                found.owner_user_id, found.id, for_update=True
            )
            if profile is None:
                raise _not_found()
            if not await self._is_linked(profile.id, purchase.trainer_id):
                raise _not_found()
            now = self._clock.now()
            existing = await self._approvals.find_pending(
                profile.id, purchase.subject_type, purchase.subject_id
            )
            if existing is not None:
                if effective_status(existing, now) is ApprovalStatus.PENDING:
                    return _to_view(existing, now)
                self._expire(existing, actor_user_id=child_user_id)
                await self._approvals.flush()  # frees the partial unique index
            # After the open-row lookup: a direct charge must not race an open request.
            if purchase.amount_cents is None and not profile.token_spend_requires_approval:
                # The caller is the child, so the message names who has to act.
                _check_if_verified(parent, "The parent account must verify its email first.")
                return None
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
        # Commit-then-raise (R-03): raising inside the block would undo what must persist.
        async with self._uow.begin():
            outcome = await self._apply(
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
        if isinstance(outcome, DomainError):
            raise outcome
        return outcome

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
    ) -> ApprovalView | DomainError:
        """An error is returned, not raised, when its row changes must be committed."""
        parent = await self._lock_active_parent(parent_id)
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
            return DomainError(ErrorCode.APPROVAL_NOT_PENDING, "This request is no longer pending.")
        # Retries of an unconfirmed charge too: `complete` may make the first charge (BR-012).
        if decision is ApprovalStatus.APPROVED:
            _check_if_verified(parent, "Verify your email first.")  # also drops the key
        failure: DomainError | None = None
        if decision is ApprovalStatus.APPROVED:
            failure = await self._complete_purchase(approval, now)
        elif approval.charge_unconfirmed_at is not None:
            charge = await self._cancel_purchase(approval.id)
            if isinstance(charge, DomainError):
                failure = charge
            elif charge is ChargeState.CHARGED:
                # The money is taken, so the row must say so; the deny itself is refused.
                self._close(approval, ApprovalStatus.APPROVED, now)
                self._notify_child(approval)
                self._record(approval, "approval.approved", parent_id, act_user_id, ctx)
                await self._idempotency.release(parent_id, key)
                return DomainError(
                    ErrorCode.INVALID_STATE_TRANSITION,
                    "The payment was already taken, so the request is recorded as approved.",
                )
            else:
                approval.charge_unconfirmed_at = None
                self._record(approval, "approval.charge_not_taken", parent_id, act_user_id, ctx)
        if failure is not None:
            self._keep_charge_outcome(approval, failure, now, parent_id, act_user_id, ctx)
            await self._idempotency.release(parent_id, key)
            return failure
        if decision is ApprovalStatus.DENIED:
            approval.parent_note = parent_note
        self._close(approval, decision, now)
        self._notify_child(approval)
        self._record(approval, f"approval.{decision.value}", parent_id, act_user_id, ctx)
        view = _to_view(approval, now)
        await self._idempotency.complete(
            parent_id, key, status=HTTPStatus.OK.value, body=to_payload(view)
        )
        return view

    def _keep_charge_outcome(
        self,
        approval: PurchaseApproval,
        failure: DomainError,
        now: datetime,
        parent_id: UUID,
        act_user_id: UUID | None,
        ctx: RequestContext | None,
    ) -> None:
        if not isinstance(failure, PurchaseNotChargedError):
            approval.charge_unconfirmed_at = approval.charge_unconfirmed_at or now
            self._record(approval, "approval.charge_unconfirmed", parent_id, act_user_id, ctx)
            return
        approval.charge_unconfirmed_at = None
        self._record(approval, "approval.charge_not_taken", parent_id, act_user_id, ctx)
        if approval.expires_at <= now:  # only the marker kept this row open
            self._expire(approval, actor_user_id=parent_id, act_user_id=act_user_id, ctx=ctx)

    async def _complete_purchase(
        self, approval: PurchaseApproval, now: datetime
    ) -> DomainError | None:
        """None: the charge exists. An error is returned when the row must change with it."""
        # Past the TTL (BR-009) only a marked row gets here: no new charge is allowed.
        if approval.expires_at <= now:
            return await self._settle_without_charging(
                approval,
                PurchaseNotChargedError(
                    ErrorCode.APPROVAL_NOT_PENDING, "This request is no longer pending."
                ),
            )
        profile = await self._players.get_owned_dependent(
            approval.parent_user_id, approval.player_profile_id
        )
        if profile is None or not await self._is_linked(profile.id, approval.trainer_id):
            message = "The player is no longer with this trainer."
            if approval.charge_unconfirmed_at is None:
                raise DomainError(ErrorCode.INVALID_STATE_TRANSITION, message)
            return await self._settle_without_charging(
                approval, PurchaseNotChargedError(ErrorCode.INVALID_STATE_TRANSITION, message)
            )
        try:
            await _bounded(
                self._purchases.complete(
                    approval_id=approval.id,
                    player_profile_id=approval.player_profile_id,
                    trainer_id=approval.trainer_id,
                    subject_type=approval.subject_type,
                    subject_id=approval.subject_id,
                    amount_cents=approval.amount_cents,
                    token_amount=approval.token_amount,
                )
            )
        except PurchaseNotChargedError as exc:
            if approval.charge_unconfirmed_at is None:
                raise  # nothing to persist
            return exc
        except Exception as exc:  # any other failure may have followed the charge
            return _unknown_outcome(approval.id, exc)
        return None

    async def _settle_without_charging(
        self, approval: PurchaseApproval, not_charged: PurchaseNotChargedError
    ) -> DomainError | None:
        """Only find out what the earlier attempt did."""
        charge = await self._cancel_purchase(approval.id)
        if isinstance(charge, DomainError):
            return charge
        return None if charge is ChargeState.CHARGED else not_charged

    async def _cancel_purchase(self, approval_id: UUID) -> ChargeState | DomainError:
        try:
            charge = await _bounded(self._purchases.cancel(approval_id=approval_id))
        except Exception as exc:
            return _unknown_outcome(approval_id, exc)
        # Only an explicit answer may clear the marker.
        if not isinstance(charge, ChargeState):
            return _unknown_outcome(approval_id, TypeError("unrecognised charge state"))
        return charge

    def _notify_child(self, approval: PurchaseApproval) -> None:
        job = JobName.NOTIFY_CHILD_DECISION
        self._queue.enqueue_after_commit(
            job,
            job_id=f"{job.value}:{approval.id}:{approval.status.value}",
            approval_id=str(approval.id),
        )

    async def _lock_active_parent(self, parent_id: UUID) -> User:
        parent = await self._users.get_for_update(parent_id)
        if parent is None or parent.status is not UserStatus.ACTIVE:
            raise _not_found()
        return parent

    async def _is_linked(self, player_id: UUID, trainer_id: UUID) -> bool:
        """Trainer row FOR SHARE: deactivation and erasure wait for this transaction."""
        if not await self._users.lock_active_trainer_for_share(trainer_id):
            return False
        link = await self._players.get_link(trainer_id, player_id, for_update=True)
        return link is not None and link.status is LinkStatus.ACTIVE

    def _close(self, approval: PurchaseApproval, status: ApprovalStatus, now: datetime) -> None:
        approval.status = status
        approval.responded_at = now

    def _record(
        self,
        approval: PurchaseApproval,
        action: str,
        parent_id: UUID,
        act_user_id: UUID | None,
        ctx: RequestContext | None,
    ) -> None:
        self._audit.record(
            action,
            actor_user_id=parent_id,
            act_user_id=act_user_id,
            target_type="purchase_approval",
            target_id=approval.id,
            ctx=ctx,
        )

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
    is_overdue = approval.expires_at <= now and approval.charge_unconfirmed_at is None

    if approval.status is ApprovalStatus.PENDING and is_overdue:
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


def _check_if_verified(parent: User, message: str) -> None:
    if not parent.is_email_verified:
        raise DomainError(ErrorCode.EMAIL_NOT_VERIFIED, message)


async def _bounded[T](call: Awaitable[T]) -> T:
    async with timeout(_GATEWAY_TIMEOUT_SECONDS):
        return await call


def _unknown_outcome(approval_id: UUID, cause: Exception) -> DomainError:
    # Type only: an adapter's message may carry payment or client data.
    _log.warning(
        "purchase_outcome_unknown", approval_id=str(approval_id), error=type(cause).__name__
    )
    error = DomainError(ErrorCode.NOT_AVAILABLE, "Purchase service did not confirm the payment.")
    error.__cause__ = cause
    return error


def _not_found() -> DomainError:
    return DomainError(ErrorCode.NOT_FOUND, "Not found.")
