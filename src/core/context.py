from dataclasses import dataclass


@dataclass(frozen=True)
class RequestContext:
    ip: str
    ip_hash: str | None
    ua_hash: str | None
    request_id: str | None
