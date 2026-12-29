from uuid import UUID, uuid7

from src.core.errors import DomainError, ErrorCode
from src.core.pagination import Cursor, PageRequest, build_page
from src.db.session import UnitOfWork
from src.models.commerce import PaymentMethod
from src.models.enums import UserStatus
from src.repositories.payment_methods import PaymentMethodRepository
from src.repositories.users import UserRepository


class PaymentMethodService:
    """Stores provider tokens only. Callers must already be refused for child logins."""

    def __init__(
        self, *, uow: UnitOfWork, methods: PaymentMethodRepository, users: UserRepository
    ) -> None:
        self._uow = uow
        self._methods = methods
        self._users = users

    async def add(self, user_id: UUID, provider_token: str) -> tuple[PaymentMethod, bool]:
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
        return method, True

    async def list_active(
        self, user_id: UUID, page: PageRequest
    ) -> tuple[list[PaymentMethod], str | None]:
        async with self._uow.begin():
            rows = await self._methods.list_active(user_id, page)
        return build_page(rows, page.limit, key=lambda row: Cursor(row.created_at, row.id))

    async def remove(self, user_id: UUID, method_id: UUID) -> None:
        async with self._uow.begin():
            method = await self._methods.get_active(user_id, method_id)
            if method is None:
                raise _not_found()
            method.is_active = False


def _not_found() -> DomainError:
    return DomainError(ErrorCode.NOT_FOUND, "Not found.")
