"""Routes whose existence is not disclosed (01.10#1).

Every refused caller gets 404, except an impersonated one: 403 on an admin route (01.07#7)
and 401 once the session has ended (01.07#4).
"""

from collections.abc import Callable, Coroutine
from http import HTTPStatus
from typing import Any

from fastapi import Request, Response
from fastapi.routing import APIRoute

from src.core.errors import DomainError, ErrorCode

_REFUSALS = (HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN)
# Refusals that keep their own answer. OpenAPI documents the same set.
DISCLOSED_CODES = frozenset({ErrorCode.IMPERSONATION_FORBIDDEN, ErrorCode.IMPERSONATION_EXPIRED})


class HiddenRoute(APIRoute):
    """Guards stay declared as dependencies; only their answer changes."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()

        async def _hidden(request: Request) -> Response:
            try:
                return await handler(request)
            except DomainError as exc:
                if exc.status in _REFUSALS and exc.code not in DISCLOSED_CODES:
                    raise DomainError(ErrorCode.NOT_FOUND, "Not found.") from exc
                raise

        return _hidden
