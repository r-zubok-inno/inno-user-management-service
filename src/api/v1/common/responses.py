from typing import Any

from src.api.v1.common.schemas import ErrorResponse
from src.core.errors import ErrorCode, status_for


def error_responses(*codes: ErrorCode) -> dict[int | str, dict[str, Any]]:
    """OpenAPI `responses=` generated from the ErrorCode table (spec conventions)."""
    grouped: dict[int, list[str]] = {}
    for code in codes:
        status = status_for(code)
        if status is not None:
            grouped.setdefault(status.value, []).append(code.value)
    return {
        status: {"model": ErrorResponse, "description": ", ".join(sorted(names))}
        for status, names in grouped.items()
    }
