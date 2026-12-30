from typing import Annotated

from fastapi import Depends

from src.api.deps import SessionDep, StateDep, get_job_queue
from src.core.ports import JobQueue
from src.services.admin import AdminService
from src.services.approvals import ApprovalService
from src.services.availability import AvailabilityService
from src.services.avatars import AvatarService
from src.services.branding import BrandingService
from src.services.child_login import ChildLoginService
from src.services.coaches import CoachService
from src.services.content import ContentService
from src.services.contexts import ContextService
from src.services.email_change import EmailChangeService
from src.services.events import EventService
from src.services.factory import ServiceBuilder
from src.services.impersonation import ImpersonationService
from src.services.payment_methods import PaymentMethodService
from src.services.players import PlayerService
from src.services.registration import RegistrationService
from src.services.rsvps import RsvpService
from src.services.share_links import ShareLinkService
from src.services.trainer_players import TrainerPlayersService


async def get_service_builder(
    state: StateDep, session: SessionDep, queue: Annotated[JobQueue, Depends(get_job_queue)]
) -> ServiceBuilder:
    return ServiceBuilder(session=session, queue=queue, deps=state.service_deps())


BuilderDep = Annotated[ServiceBuilder, Depends(get_service_builder)]


async def get_approval_service(builder: BuilderDep) -> ApprovalService:
    return builder.approvals()


async def get_availability_service(builder: BuilderDep) -> AvailabilityService:
    return builder.availability()


async def get_avatar_service(builder: BuilderDep) -> AvatarService:
    return builder.avatars()


async def get_branding_service(builder: BuilderDep) -> BrandingService:
    return builder.branding()


async def get_coach_service(builder: BuilderDep) -> CoachService:
    return builder.coaches()


async def get_context_service(builder: BuilderDep) -> ContextService:
    return builder.contexts()


async def get_email_change_service(builder: BuilderDep) -> EmailChangeService:
    return builder.email_change()


async def get_event_service(builder: BuilderDep) -> EventService:
    return builder.events()


async def get_rsvp_service(builder: BuilderDep) -> RsvpService:
    return builder.rsvps()


async def get_payment_method_service(builder: BuilderDep) -> PaymentMethodService:
    return builder.payment_methods()


async def get_player_service(builder: BuilderDep) -> PlayerService:
    return builder.players()


async def get_child_login_service(builder: BuilderDep) -> ChildLoginService:
    return builder.child_logins()


async def get_share_link_service(builder: BuilderDep) -> ShareLinkService:
    return builder.share_links()


async def get_registration_service(builder: BuilderDep) -> RegistrationService:
    return builder.registration()


async def get_trainer_players_service(builder: BuilderDep) -> TrainerPlayersService:
    return builder.trainer_players()


async def get_impersonation_service(builder: BuilderDep) -> ImpersonationService:
    return builder.impersonation()


async def get_admin_service(builder: BuilderDep) -> AdminService:
    return builder.admin()


async def get_content_service(builder: BuilderDep) -> ContentService:
    return builder.content()
