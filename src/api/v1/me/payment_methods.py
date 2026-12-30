from http import HTTPStatus
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Response

from src.api.deps import Principal, RequestContextDep, forbid_impersonation, require_parent
from src.api.providers import get_payment_method_service
from src.api.v1.common.pagination import PageDep
from src.api.v1.common.responses import error_responses
from src.api.v1.common.schemas import CursorPage
from src.api.v1.me.payment_method_schemas import AddPaymentMethod, PaymentMethodResponse
from src.core.errors import ErrorCode
from src.services.payment_methods import PaymentMethodService

router = APIRouter(prefix="/me/payment-methods", tags=["payment methods"])

_ParentDep = Annotated[Principal, Depends(require_parent)]
_ServiceDep = Annotated[PaymentMethodService, Depends(get_payment_method_service)]


@router.get(
    "",
    response_model=CursorPage[PaymentMethodResponse],
    summary="List my payment methods",
    operation_id="payment_methods_list",
    responses=error_responses(
        ErrorCode.UNAUTHENTICATED, ErrorCode.FORBIDDEN, ErrorCode.VALIDATION_ERROR
    ),
)
async def list_payment_methods(
    principal: _ParentDep, service: _ServiceDep, page: PageDep
) -> CursorPage[PaymentMethodResponse]:
    methods, next_cursor = await service.list_active(principal.user_id, page)
    return CursorPage(
        items=[PaymentMethodResponse.model_validate(method) for method in methods],
        next_cursor=next_cursor,
    )


@router.post(
    "",
    response_model=PaymentMethodResponse,
    status_code=HTTPStatus.CREATED,
    summary="Add a payment method token",
    operation_id="payment_methods_add",
    # A stored method outlives the impersonation session.
    dependencies=[Depends(forbid_impersonation)],
    responses={
        HTTPStatus.OK.value: {"model": PaymentMethodResponse},
        **error_responses(
            ErrorCode.UNAUTHENTICATED,
            ErrorCode.FORBIDDEN,
            ErrorCode.NOT_FOUND,
            ErrorCode.VALIDATION_ERROR,
        ),
    },
)
async def add_payment_method(
    body: AddPaymentMethod,
    response: Response,
    principal: _ParentDep,
    service: _ServiceDep,
    ctx: RequestContextDep,
) -> PaymentMethodResponse:
    method, is_new = await service.add(principal.user_id, body.provider_token, ctx=ctx)
    if not is_new:
        response.status_code = HTTPStatus.OK
    return PaymentMethodResponse.model_validate(method)


@router.delete(
    "/{method_id}",
    status_code=HTTPStatus.NO_CONTENT,
    response_class=Response,
    summary="Remove a payment method",
    operation_id="payment_methods_remove",
    responses=error_responses(ErrorCode.UNAUTHENTICATED, ErrorCode.FORBIDDEN, ErrorCode.NOT_FOUND),
)
async def remove_payment_method(
    method_id: UUID, principal: _ParentDep, service: _ServiceDep, ctx: RequestContextDep
) -> Response:
    await service.remove(principal.user_id, method_id, act_user_id=principal.act, ctx=ctx)
    return Response(status_code=HTTPStatus.NO_CONTENT)
