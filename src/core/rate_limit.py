from collections.abc import Awaitable
from dataclasses import dataclass
from hashlib import sha256
from typing import cast

from redis.asyncio import Redis

from src.core.errors import DomainError, ErrorCode
from src.core.ports import Clock


@dataclass(frozen=True)
class RateRule:
    name: str
    limit: int
    window_seconds: int


LOGIN_PER_IP = RateRule("login_ip", 10, 60)
LOGIN_PER_IDENTIFIER = RateRule("login_identifier", 5, 60)
LOGIN_PER_USER = RateRule("login_user", 5, 60)
REGISTER_PER_IP = RateRule("register_ip", 10, 60)  # decision P2-D18
PASSWORD_RESET_PER_EMAIL = RateRule("reset_email", 5, 3600)
VERIFY_RESEND_PER_USER = RateRule("verify_resend_user", 3, 3600)
EMAIL_CHANGE_PER_USER = RateRule("email_change_user", 3, 3600)  # decision P2-D22
RESEND_INVITE_PER_TARGET = RateRule("resend_invite_target", 3, 3600)
SHARE_BLOCKED_NOTICE_PER_CHILD = RateRule("share_blocked_notice", 1, 86400)  # P4-D7
DEFAULT_PER_PRINCIPAL = RateRule("default_principal", 300, 60)
DEFAULT_PER_IP = RateRule("default_ip", 300, 60)  # decision A3


class RateLimiter:
    """Fixed window on Redis; the subject is hashed so emails never appear in key names."""

    def __init__(self, redis: Redis, clock: Clock) -> None:
        self._redis = redis
        self._clock = clock

    async def hit(self, rule: RateRule, subject: str) -> None:
        now, window, key = self._slot(rule, subject)
        async with self._redis.pipeline(transaction=True) as pipeline:
            pipeline.incr(key)
            pipeline.expire(key, rule.window_seconds + 1, nx=True)
            count, _ = await pipeline.execute()
        if count > rule.limit:
            raise _limited(rule, now, window)

    async def check(self, rule: RateRule, subject: str) -> None:
        """Refuse when the window is already exhausted, without counting this call."""
        now, window, key = self._slot(rule, subject)
        raw = await cast("Awaitable[str | None]", self._redis.get(key))
        if raw is not None and int(raw) >= rule.limit:
            raise _limited(rule, now, window)

    def _slot(self, rule: RateRule, subject: str) -> tuple[int, int, str]:
        now = int(self._clock.now().timestamp())
        window = now // rule.window_seconds
        digest = sha256(subject.lower().encode()).hexdigest()[:32]
        return now, window, f"rl:{rule.name}:{digest}:{window}"


def _limited(rule: RateRule, now: int, window: int) -> DomainError:
    retry_after = max(1, (window + 1) * rule.window_seconds - now)
    return DomainError(
        ErrorCode.RATE_LIMITED,
        "Too many requests.",
        headers={"Retry-After": str(retry_after)},
    )
