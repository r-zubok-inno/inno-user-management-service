from collections.abc import Mapping
from uuid import UUID, uuid7

from src.core.context import RequestContext
from src.core.ports import Clock
from src.models.audit import AuditLog
from src.repositories.audit import AuditRepository

IMPERSONATION_REQUEST_ACTION = "impersonation.request"


class AuditService:
    """Append-only. `metadata` may hold ids, codes and field names only, never PII."""

    def __init__(self, repository: AuditRepository, clock: Clock) -> None:
        self._repository = repository
        self._clock = clock

    def record(
        self,
        action: str,
        *,
        actor_user_id: UUID | None,
        target_type: str,
        target_id: UUID | None,
        metadata: Mapping[str, str | None] | None = None,
        act_user_id: UUID | None = None,
        ctx: RequestContext | None = None,
    ) -> None:
        self._repository.add(
            AuditLog(
                id=uuid7(),
                actor_user_id=actor_user_id,
                act_user_id=act_user_id,
                action=action,
                target_type=target_type,
                target_id=target_id,
                metadata_=dict(metadata) if metadata else None,
                request_id=ctx.request_id if ctx else None,
                ip_hash=ctx.ip_hash if ctx else None,
                occurred_at=self._clock.now(),
            )
        )

    async def has_entry(
        self, action: str, *, target_type: str, target_id: UUID, key: str, value: str
    ) -> bool:
        return await self._repository.has_entry(
            action, target_type=target_type, target_id=target_id, key=key, value=value
        )
