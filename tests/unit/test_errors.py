from http import HTTPStatus

from pytest import mark

from src.core.errors import DomainError, ErrorCode, status_for

_EXPECTED_COUNT = 41


def test__error_code__catalogue_size_is_stable() -> None:
    assert len(ErrorCode) == _EXPECTED_COUNT


def test__error_code__every_code_has_an_http_status() -> None:
    assert {code for code in ErrorCode if status_for(code) is None} == set()


@mark.parametrize(
    ("code", "status"),
    [
        (ErrorCode.VALIDATION_ERROR, HTTPStatus.UNPROCESSABLE_ENTITY),
        (ErrorCode.INVALID_CREDENTIALS, HTTPStatus.UNAUTHORIZED),
        (ErrorCode.REFRESH_REUSE_DETECTED, HTTPStatus.UNAUTHORIZED),
        (ErrorCode.PASSWORD_CHANGE_REQUIRED, HTTPStatus.FORBIDDEN),
        (ErrorCode.CONTEXT_NOT_LINKED, HTTPStatus.NOT_FOUND),
        (ErrorCode.EMAIL_TAKEN, HTTPStatus.CONFLICT),
        (ErrorCode.TENANT_NOT_EMPTY, HTTPStatus.CONFLICT),
        (ErrorCode.TARGET_NOT_ACTIVE, HTTPStatus.CONFLICT),
        (ErrorCode.TOKEN_INVALID, HTTPStatus.BAD_REQUEST),
        (ErrorCode.WEAK_PASSWORD, HTTPStatus.UNPROCESSABLE_ENTITY),
        (ErrorCode.RATE_LIMITED, HTTPStatus.TOO_MANY_REQUESTS),
        (ErrorCode.NOT_AVAILABLE, HTTPStatus.BAD_GATEWAY),
        (ErrorCode.AUDIT_UNAVAILABLE, HTTPStatus.SERVICE_UNAVAILABLE),
        (ErrorCode.INTERNAL_ERROR, HTTPStatus.INTERNAL_SERVER_ERROR),
    ],
)
def test__error_code__maps_to_catalogue_status(code: ErrorCode, status: HTTPStatus) -> None:
    assert DomainError(code, "message").status == status
