from http import HTTPStatus
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Response

from src.api.deps import Principal, forbid_impersonation, require_role
from src.api.providers import get_child_login_service, get_player_service
from src.api.v1.common.pagination import PageDep
from src.api.v1.common.responses import error_responses
from src.api.v1.common.schemas import CursorPage
from src.api.v1.me.player_schemas import (
    AddTrainerLinkRequest,
    ChildLoginResponse,
    CreateChildLogin,
    CreateDependent,
    PlayerProfileResponse,
    TrainerLinkOut,
    UpdateDependent,
    to_link_out,
    to_player_response,
)
from src.core.errors import ErrorCode
from src.models.enums import Role
from src.services.child_login import ChildLoginService
from src.services.players import NewDependent, PlayerService

router = APIRouter(prefix="/me/players", tags=["players"])

_PlayerDep = Annotated[Principal, Depends(require_role(Role.PLAYER))]
_ServiceDep = Annotated[PlayerService, Depends(get_player_service)]


@router.get(
    "",
    response_model=CursorPage[PlayerProfileResponse],
    summary="List my dependents",
    operation_id="players_list",
    responses=error_responses(ErrorCode.UNAUTHENTICATED, ErrorCode.FORBIDDEN),
)
async def list_players(
    principal: _PlayerDep, service: _ServiceDep, page: PageDep
) -> CursorPage[PlayerProfileResponse]:
    views, next_cursor = await service.list_dependents(principal.user_id, page)
    return CursorPage(items=[to_player_response(view) for view in views], next_cursor=next_cursor)


@router.post(
    "",
    status_code=HTTPStatus.CREATED,
    response_model=PlayerProfileResponse,
    summary="Create a dependent",
    operation_id="players_create",
    responses=error_responses(
        ErrorCode.CHILD_FORBIDDEN,
        ErrorCode.NOT_FOUND,
        ErrorCode.DUPLICATE_PLAYER,
        ErrorCode.VALIDATION_ERROR,
        ErrorCode.INVALID_AGE,
    ),
)
async def create_player(
    body: CreateDependent,
    principal: _PlayerDep,
    service: _ServiceDep,
    allow_duplicate: bool = False,
) -> PlayerProfileResponse:
    data = NewDependent(
        display_name=body.display_name,
        birth_date=body.birth_date,
        gender=body.gender,
        school=body.school,
        jersey_number=body.jersey_number,
        emergency_contact=body.emergency_contact.model_dump() if body.emergency_contact else None,
        trainer_ids=body.trainer_ids,
        token_spend_requires_approval=body.token_spend_requires_approval,
    )
    view = await service.create(principal.user_id, data, allow_duplicate=allow_duplicate)
    return to_player_response(view)


@router.get(
    "/{player_id}",
    response_model=PlayerProfileResponse,
    summary="Get a dependent",
    operation_id="players_get",
    responses=error_responses(ErrorCode.NOT_FOUND),
)
async def get_player(
    player_id: UUID, principal: _PlayerDep, service: _ServiceDep
) -> PlayerProfileResponse:
    return to_player_response(await service.get(principal.user_id, player_id))


@router.patch(
    "/{player_id}",
    response_model=PlayerProfileResponse,
    summary="Update a dependent",
    operation_id="players_update",
    responses=error_responses(
        ErrorCode.NOT_FOUND,
        ErrorCode.DUPLICATE_PLAYER,
        ErrorCode.VALIDATION_ERROR,
        ErrorCode.INVALID_AGE,
    ),
)
async def update_player(
    player_id: UUID,
    body: UpdateDependent,
    principal: _PlayerDep,
    service: _ServiceDep,
    allow_duplicate: bool = False,
) -> PlayerProfileResponse:
    changes = body.model_dump(exclude_unset=True)
    view = await service.update(
        principal.user_id, player_id, changes, allow_duplicate=allow_duplicate
    )
    return to_player_response(view)


@router.delete(
    "/{player_id}",
    status_code=HTTPStatus.NO_CONTENT,
    response_class=Response,
    summary="Remove a dependent (soft)",
    operation_id="players_delete",
    responses=error_responses(
        ErrorCode.CHILD_FORBIDDEN,
        ErrorCode.NOT_FOUND,
        ErrorCode.ACTIVE_COMMITMENTS,
        ErrorCode.NOT_AVAILABLE,
    ),
)
async def delete_player(player_id: UUID, principal: _PlayerDep, service: _ServiceDep) -> Response:
    await service.delete(principal.user_id, player_id)
    return Response(status_code=HTTPStatus.NO_CONTENT)


@router.post(
    "/{player_id}/trainers",
    response_model=TrainerLinkOut,
    summary="Link a dependent to one of my trainers",
    operation_id="players_add_trainer",
    responses={HTTPStatus.CREATED: {"model": TrainerLinkOut}}
    | error_responses(ErrorCode.CHILD_FORBIDDEN, ErrorCode.NOT_FOUND, ErrorCode.VALIDATION_ERROR),
)
async def add_trainer_link(
    player_id: UUID,
    body: AddTrainerLinkRequest,
    principal: _PlayerDep,
    service: _ServiceDep,
    response: Response,
) -> TrainerLinkOut:
    link, is_new = await service.add_trainer(principal.user_id, player_id, body.trainer_id)
    response.status_code = HTTPStatus.CREATED if is_new else HTTPStatus.OK
    return to_link_out(link)


@router.delete(
    "/{player_id}/trainers/{trainer_id}",
    status_code=HTTPStatus.NO_CONTENT,
    response_class=Response,
    summary="Unlink a dependent from a trainer (soft)",
    operation_id="players_remove_trainer",
    responses=error_responses(
        ErrorCode.CHILD_FORBIDDEN,
        ErrorCode.NOT_FOUND,
        ErrorCode.ACTIVE_COMMITMENTS,
        ErrorCode.NOT_AVAILABLE,
    ),
)
async def remove_trainer_link(
    player_id: UUID, trainer_id: UUID, principal: _PlayerDep, service: _ServiceDep
) -> Response:
    await service.remove_trainer(principal.user_id, player_id, trainer_id)
    return Response(status_code=HTTPStatus.NO_CONTENT)


@router.post(
    "/{player_id}/login",
    status_code=HTTPStatus.CREATED,
    response_model=ChildLoginResponse,
    summary="Create login credentials for a dependent",
    operation_id="players_create_login",
    dependencies=[Depends(forbid_impersonation)],
    responses=error_responses(
        ErrorCode.FORBIDDEN,
        ErrorCode.IMPERSONATION_FORBIDDEN,
        ErrorCode.CHILD_FORBIDDEN,
        ErrorCode.NOT_FOUND,
        ErrorCode.USERNAME_TAKEN,
        ErrorCode.EMAIL_TAKEN,
        ErrorCode.INVALID_STATE_TRANSITION,
        ErrorCode.VALIDATION_ERROR,
        ErrorCode.WEAK_PASSWORD,
    ),
)
async def create_child_login(
    player_id: UUID,
    body: CreateChildLogin,
    principal: _PlayerDep,
    service: Annotated[ChildLoginService, Depends(get_child_login_service)],
) -> ChildLoginResponse:
    result = await service.create(
        principal.user_id,
        player_id,
        username=body.username,
        password=body.password,
        email=body.email,
    )
    return ChildLoginResponse(
        player_profile_id=result.player_profile_id,
        user_id=result.user_id,
        username=result.username,
    )
