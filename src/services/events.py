from dataclasses import asdict, dataclass
from datetime import datetime
from uuid import UUID, uuid7

from src.core.errors import DomainError, ErrorCode
from src.core.pagination import Cursor, PageRequest, build_page
from src.core.ports import Clock
from src.db.session import UnitOfWork
from src.models.commerce import Event
from src.repositories.events import EventRepository
from src.repositories.users import UserRepository


@dataclass(frozen=True)
class NewEvent:
    title: str
    starts_at: datetime
    ends_at: datetime
    timezone: str
    price_cents: int | None
    token_price: int | None


class EventService:
    def __init__(
        self,
        *,
        uow: UnitOfWork,
        events: EventRepository,
        users: UserRepository,
        clock: Clock,
    ) -> None:
        self._uow = uow
        self._events = events
        self._users = users
        self._clock = clock

    async def create(self, trainer_id: UUID, new: NewEvent) -> Event:
        async with self._uow.begin():
            if not await self._users.lock_active_trainer_for_share(trainer_id):
                raise DomainError(ErrorCode.NOT_FOUND, "Not found.")
            event = Event(id=uuid7(), trainer_id=trainer_id, **asdict(new))
            self._events.add(event)
        return event

    async def list_upcoming(
        self, trainer_id: UUID, page: PageRequest
    ) -> tuple[list[Event], str | None]:
        async with self._uow.begin():
            rows = await self._events.list_upcoming(trainer_id, page, now=self._clock.now())
        return build_page(rows, page.limit, key=lambda row: Cursor(row.created_at, row.id))
