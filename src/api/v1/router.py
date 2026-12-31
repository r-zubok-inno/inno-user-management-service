from fastapi import APIRouter

from src.api.v1.admin.routes import router as admin_router
from src.api.v1.auth.routes import router as auth_router
from src.api.v1.content.routes import router as content_router
from src.api.v1.events.routes import router as events_router
from src.api.v1.me.approvals import router as approvals_router
from src.api.v1.me.availability import router as availability_router
from src.api.v1.me.coach import router as coach_router
from src.api.v1.me.payment_methods import router as payment_methods_router
from src.api.v1.me.players import router as players_router
from src.api.v1.me.routes import router as me_router
from src.api.v1.public.routes import router as public_router
from src.api.v1.trainer.routes import router as trainer_router

api_router = APIRouter()
api_router.include_router(auth_router)
api_router.include_router(me_router)
api_router.include_router(approvals_router)
api_router.include_router(coach_router)
api_router.include_router(players_router)
api_router.include_router(payment_methods_router)
api_router.include_router(availability_router)
api_router.include_router(trainer_router)
api_router.include_router(events_router)
api_router.include_router(content_router)
api_router.include_router(admin_router)
api_router.include_router(public_router)
