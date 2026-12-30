"""Routes whose existence is not disclosed: every refused caller gets 404 (01.10#1)."""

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
                if exc.status in _REFUSALS:
                    raise DomainError(ErrorCode.NOT_FOUND, "Not found.") from exc
                raise

        return _hidden
