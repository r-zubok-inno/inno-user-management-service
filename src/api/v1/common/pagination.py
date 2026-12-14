from typing import Annotated

from fastapi import Depends, Query

from src.core.pagination import DEFAULT_LIMIT, MAX_LIMIT, PageRequest, decode_cursor


async def page_request(
    cursor: Annotated[str | None, Query(max_length=200)] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
) -> PageRequest:
    return PageRequest(limit=limit, after=decode_cursor(cursor) if cursor else None)


PageDep = Annotated[PageRequest, Depends(page_request)]
