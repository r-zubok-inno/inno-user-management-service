from uuid import UUID, uuid7

from src.core.context import RequestContext
from src.core.errors import DomainError, ErrorCode
from src.core.pagination import Cursor, PageRequest, build_page
from src.db.session import UnitOfWork
from src.models.commerce import PaymentMethod
from src.models.enums import UserStatus
from src.repositories.payment_methods import PaymentMethodRepository
from src.repositories.users import UserRepository
from src.services.audit import AuditService


class PaymentMethodService:
    """Stores provider tokens only. Callers must already be refused for child logins."""

    def __init__(
        self,
        *,
        uow: UnitOfWork,
        methods: PaymentMethodRepository,
        users: UserRepository,
        audit: AuditService,
    ) -> None:
        self._uow = uow
        self._methods = methods
        self._users = users
        self._audit = audit

    async def add(
        self, user_id: UUID, provider_token: str, *, ctx: RequestContext | None = None
    ) -> tuple[PaymentMethod, bool]:
        """The method and whether it is new."""
        async with self._uow.begin():
            # Serialises with erasure and with a parallel add of the same token.
            user = await self._users.get_for_update(user_id)
            if user is None or user.status is not UserStatus.ACTIVE:
                raise _not_found()
            existing = await self._methods.find_active(user_id, provider_token)
            if existing is not None:
                return existing, False
            method = PaymentMethod(id=uuid7(), user_id=user_id, provider_token=provider_token)
            await self._methods.add(method)
            self._record("payment_method.added", user_id, method.id, None, ctx)
        return method, True

    async def list_active(
        self, user_id: UUID, page: PageRequest
    ) -> tuple[list[PaymentMethod], str | None]:
        async with self._uow.begin():
            rows = await self._methods.list_active(user_id, page)
        return build_page(rows, page.limit, key=lambda row: Cursor(row.created_at, row.id))

    async def remove(
        self,
        user_id: UUID,
        method_id: UUID,
        *,
        act_user_id: UUID | None = None,
        ctx: RequestContext | None = None,
    ) -> None:
        async with self._uow.begin():
            # Serialises with erasure and with a parallel removal of the same method.
            if await self._users.get_for_update(user_id) is None:
                raise _not_found()
            method = await self._methods.get_active(user_id, method_id)
            if method is None:
                raise _not_found()
            method.is_active = False
            self._record("payment_method.removed", user_id, method.id, act_user_id, ctx)

    def _record(
        self,
        action: str,
        user_id: UUID,
        method_id: UUID,
        act_user_id: UUID | None,
        ctx: RequestContext | None,
    ) -> None:
        self._audit.record(
            action,
            actor_user_id=user_id,
            act_user_id=act_user_id,
            target_type="payment_method",
            target_id=method_id,
            ctx=ctx,
        )


def _not_found() -> DomainError:
    return DomainError(ErrorCode.NOT_FOUND, "Not found.")
