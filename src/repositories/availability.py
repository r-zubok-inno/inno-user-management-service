from collections.abc import Sequence
from uuid import UUID, uuid7

from sqlalchemy import Text, delete, func, literal, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.availability import Window
from src.models.enums import AvailabilitySubject
from src.models.profiles import AvailabilityWindow


class AvailabilityRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def list_for(
        self, subject_type: AvailabilitySubject, subject_id: UUID
    ) -> list[AvailabilityWindow]:
        result = await self._session.execute(
            select(AvailabilityWindow)
            .where(
                AvailabilityWindow.subject_type == subject_type,
                AvailabilityWindow.subject_id == subject_id,
            )
            .order_by(AvailabilityWindow.weekday, AvailabilityWindow.start_time)
            .execution_options(populate_existing=True)
        )
        return list(result.scalars())

    async def replace(
        self, subject_type: AvailabilitySubject, subject_id: UUID, windows: Sequence[Window]
    ) -> None:
        """Delete + insert under a per-subject advisory lock so concurrent PUTs serialize."""
        await self._session.execute(
            select(
                func.pg_advisory_xact_lock(
                    func.hashtextextended(
                        literal(f"availability:{subject_type}:{subject_id}", Text), 0
                    )
                )
            )
        )
        await self._session.execute(
            delete(AvailabilityWindow)
            .where(
                AvailabilityWindow.subject_type == subject_type,
                AvailabilityWindow.subject_id == subject_id,
            )
            .execution_options(synchronize_session=False)
        )
        self._session.add_all(
            AvailabilityWindow(
                id=uuid7(),
                subject_type=subject_type,
                subject_id=subject_id,
                weekday=window.weekday,
                start_time=window.start_time,
                end_time=window.end_time,
                is_available=window.is_available,
            )
            for window in windows
        )
        await self._session.flush()  # the GiST constraint fires here
