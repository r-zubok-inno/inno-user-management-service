from re import compile as re_compile
from uuid import uuid4

from fastapi import Request, Response
from starlette.middleware.base import RequestResponseEndpoint
from structlog.contextvars import bind_contextvars, clear_contextvars

REQUEST_ID_HEADER = "X-Request-Id"
IMPERSONATED_BY_HEADER = "X-Impersonated-By"
_VALID_REQUEST_ID = re_compile(r"^[A-Za-z0-9-]{8,64}$")


async def request_id_middleware(request: Request, call_next: RequestResponseEndpoint) -> Response:
    inbound = request.headers.get(REQUEST_ID_HEADER, "")
    request_id = inbound if _VALID_REQUEST_ID.match(inbound) else uuid4().hex
    request.state.request_id = request_id
    clear_contextvars()
    bind_contextvars(request_id=request_id)
    response = await call_next(request)
    response.headers[REQUEST_ID_HEADER] = request_id
    return response
