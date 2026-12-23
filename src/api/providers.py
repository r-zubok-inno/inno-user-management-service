from typing import Annotated

from fastapi import Depends

from src.api.deps import SessionDep, StateDep, get_job_queue
from src.core.ports import JobQueue
from src.services.contexts import ContextService
from src.services.factory import ServiceBuilder
from src.services.players import PlayerService


async def get_service_builder(
    state: StateDep, session: SessionDep, queue: Annotated[JobQueue, Depends(get_job_queue)]
) -> ServiceBuilder:
    return ServiceBuilder(session=session, queue=queue, deps=state.service_deps())


BuilderDep = Annotated[ServiceBuilder, Depends(get_service_builder)]


async def get_context_service(builder: BuilderDep) -> ContextService:
    return builder.contexts()


async def get_player_service(builder: BuilderDep) -> PlayerService:
    return builder.players()
