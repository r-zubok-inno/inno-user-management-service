from datetime import datetime
from uuid import UUID

from pydantic import Field

from src.api.v1.auth.schemas import TokenPair, to_token_pair
from src.api.v1.common.schemas import StrictRequest
from src.services.impersonation import ImpersonationStarted


class ImpersonateRequest(StrictRequest):
    reason: str = Field(min_length=5, max_length=500)


class ImpersonationResponse(TokenPair):
    session_id: UUID
    expires_at: datetime
    target_user_id: UUID


def to_impersonation_response(started: ImpersonationStarted) -> ImpersonationResponse:
    pair = to_token_pair(started.tokens)
    return ImpersonationResponse(
        **pair.model_dump(),
        session_id=started.session_id,
        expires_at=started.expires_at,
        target_user_id=started.target_user_id,
    )
