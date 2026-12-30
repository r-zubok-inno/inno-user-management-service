"""Routes whose existence is not disclosed (01.10#1).

Every refused caller gets 404, except an impersonated one, who gets 403 (01.07#7).
"""

from collections.abc import Callable, Coroutine
from http import HTTPStatus
from typing import Any

from fastapi import Request, Response
from fastapi.routing import APIRoute

from src.core.errors import DomainError, ErrorCode

_REFUSALS = (HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN)


class HiddenRoute(APIRoute):
    """Guards stay declared as dependencies; only their answer changes."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()

        async def _hidden(request: Request) -> Response:
            try:
                return await handler(request)
            except DomainError as exc:
                if exc.status in _REFUSALS and exc.code is not ErrorCode.IMPERSONATION_FORBIDDEN:
                    raise DomainError(ErrorCode.NOT_FOUND, "Not found.") from exc
                raise

        return _hidden
