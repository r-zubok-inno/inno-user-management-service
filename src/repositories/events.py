from collections.abc import Sequence
from datetime import datetime
from uuid import UUID

from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.pagination import PageRequest
from src.models.commerce import Event, Rsvp
from src.models.enums import RsvpStatus
from src.repositories.keyset import keyset_after


class EventRepository:
    """Every read takes the tenant id: there is no bare get."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    def add(self, event: Event) -> None:
        self._session.add(event)

    async def get(self, trainer_id: UUID, event_id: UUID) -> Event | None:
        result = await self._session.execute(
            select(Event).where(Event.id == event_id, Event.trainer_id == trainer_id)
        )
        return result.scalar_one_or_none()

    async def list_upcoming(
        self, trainer_id: UUID, page: PageRequest, *, now: datetime
    ) -> Sequence[Event]:
        result = await self._session.execute(
            select(Event)
            .where(
                Event.trainer_id == trainer_id,
                Event.ends_at > now,
                keyset_after(Event.created_at, Event.id, page.after),
            )
            .order_by(Event.created_at, Event.id)
            .limit(page.fetch_size)
        )
        return result.scalars().all()

    async def is_booked(self, player_profile_id: UUID, event_id: UUID) -> bool:
        result = await self._session.execute(
            select(
                exists().where(
                    Rsvp.player_profile_id == player_profile_id,
                    Rsvp.event_id == event_id,
                    Rsvp.status == RsvpStatus.CONFIRMED,
                )
            )
        )
        return bool(result.scalar_one())
