from http import HTTPStatus

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from structlog import get_logger

from src.api.middleware import IMPERSONATED_BY_HEADER, REQUEST_ID_HEADER
from src.api.v1.common.schemas import ErrorDetail, ErrorResponse
from src.core.errors import DomainError, ErrorCode, ErrorDetailData

_logger = get_logger(__name__)
_HTTP_FALLBACK_CODES = {
    HTTPStatus.UNAUTHORIZED: ErrorCode.UNAUTHENTICATED,
    HTTPStatus.FORBIDDEN: ErrorCode.FORBIDDEN,
    HTTPStatus.NOT_FOUND: ErrorCode.NOT_FOUND,
    HTTPStatus.UNPROCESSABLE_ENTITY: ErrorCode.VALIDATION_ERROR,
}


def register_exception_handlers(app: FastAPI) -> None:
    app.add_exception_handler(DomainError, _handle_domain_error)
    app.add_exception_handler(RequestValidationError, _handle_validation_error)
    app.add_exception_handler(StarletteHTTPException, _handle_http_exception)
    app.add_exception_handler(Exception, _handle_unexpected)


def domain_error_response(request: Request, exc: DomainError) -> JSONResponse:
    details: list[ErrorDetail] | dict[str, str | list[str]] | None
    if exc.details is None:
        details = None
    elif isinstance(exc.details, dict):
        details = dict(exc.details)
    else:
        details = [_to_detail(item) for item in exc.details if isinstance(item, ErrorDetailData)]
    return _render(request, exc.status, exc.code, exc.message, details, exc.headers)


async def _handle_domain_error(request: Request, exc: Exception) -> JSONResponse:
    if not isinstance(exc, DomainError):
        raise exc
    return domain_error_response(request, exc)


async def _handle_validation_error(request: Request, exc: Exception) -> JSONResponse:
    if not isinstance(exc, RequestValidationError):
        raise exc
    # Never echo `input`: it may contain a password.
    details = [
        ErrorDetail(
            field=".".join(str(part) for part in error["loc"][1:]) or None,
            message=str(error["msg"]),
            code=str(error["type"]),
        )
        for error in exc.errors()
    ]
    return _render(
        request,
        HTTPStatus.UNPROCESSABLE_ENTITY,
        ErrorCode.VALIDATION_ERROR,
        "Request validation failed.",
        details,
        {},
    )


async def _handle_http_exception(request: Request, exc: Exception) -> JSONResponse:
    if not isinstance(exc, StarletteHTTPException):
        raise exc
    status = HTTPStatus(exc.status_code)
    code = _HTTP_FALLBACK_CODES.get(status, ErrorCode.INTERNAL_ERROR)
    return _render(request, status, code, status.phrase, None, dict(exc.headers or {}))


async def _handle_unexpected(request: Request, exc: Exception) -> JSONResponse:
    _logger.error("request.unhandled_error", exc_info=exc)
    return _render(
        request,
        HTTPStatus.INTERNAL_SERVER_ERROR,
        ErrorCode.INTERNAL_ERROR,
        "Internal server error.",
        None,
        {},
    )


def _to_detail(item: ErrorDetailData) -> ErrorDetail:
    return ErrorDetail(field=item.field, message=item.message, code=item.code)


def _render(
    request: Request,
    status: HTTPStatus,
    code: ErrorCode,
    message: str,
    details: list[ErrorDetail] | dict[str, str | list[str]] | None,
    headers: dict[str, str],
) -> JSONResponse:
    request_id = str(getattr(request.state, "request_id", "unknown"))
    body = ErrorResponse(
        status_code=status.value,
        error=status.phrase,
        error_code=code,
        message=message,
        details=details,
        request_id=request_id,
    )
    response_headers = {**headers, REQUEST_ID_HEADER: request_id}
    impersonated_by: str | None = getattr(request.state, "impersonated_by", None)
    if impersonated_by is not None:
        response_headers[IMPERSONATED_BY_HEADER] = impersonated_by
    return JSONResponse(
        status_code=status.value,
        content=body.model_dump(mode="json"),
        headers=response_headers,
    )
