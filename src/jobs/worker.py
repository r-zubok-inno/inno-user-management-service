from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from arq import cron, func
from arq.connections import RedisSettings
from arq.worker import Function

from src.core.clock import SystemClock
from src.core.config import get_settings
from src.core.logging import configure_logging
from src.db.session import create_engine, create_session_factory
from src.integrations.console_email import ConsoleEmailSender
from src.integrations.s3_storage import build_object_storage
from src.jobs.identity_jobs import (
    expire_impersonation_sessions,
    expire_purchase_approvals,
    notify_child_decision,
    notify_parent_approval_request,
    notify_parent_share_link_blocked,
    purge_erased_objects,
    purge_erasure_ledger,
    purge_expired_tokens,
    purge_idempotency_keys,
    send_email_change,
    send_password_reset,
    send_trainer_invite,
    send_verification_email,
    send_welcome_email,
    sweep_erased_objects,
)

_EVERY_FIVE_MINUTES = set(range(0, 60, 5))
_NIGHTLY_HOUR = 3
# ARQ refuses a job id while its result is kept: one notice per child and link per window.
_BLOCKED_NOTICE_MERGE_SECONDS = 3600


async def on_startup(ctx: dict[str, Any]) -> None:
    settings = get_settings()
    configure_logging()
    engine = create_engine(settings.database_url)
    clock = SystemClock()
    ctx.update(
        settings=settings,
        clock=clock,
        engine=engine,
        session_factory=create_session_factory(engine),
        email_sender=ConsoleEmailSender(settings),
        object_storage=build_object_storage(settings, clock),
    )


async def on_shutdown(ctx: Mapping[str, Any]) -> None:
    await ctx["engine"].dispose()


class WorkerSettings:
    functions: list[Callable[..., Awaitable[None]] | Function] = [
        send_password_reset,
        send_verification_email,
        send_trainer_invite,
        send_welcome_email,
        send_email_change,
        notify_parent_approval_request,
        notify_child_decision,
        func(notify_parent_share_link_blocked, keep_result=_BLOCKED_NOTICE_MERGE_SECONDS),
        purge_erased_objects,
    ]
    cron_jobs = [
        cron(expire_impersonation_sessions, minute=_EVERY_FIVE_MINUTES),
        cron(purge_erasure_ledger, hour=_NIGHTLY_HOUR, minute=0),
        cron(expire_purchase_approvals, minute=_EVERY_FIVE_MINUTES),
        cron(purge_idempotency_keys, hour=_NIGHTLY_HOUR, minute=30),
        cron(purge_expired_tokens, hour=_NIGHTLY_HOUR, minute=15),
        cron(sweep_erased_objects, hour=_NIGHTLY_HOUR, minute=45),
    ]
    on_startup = on_startup
    on_shutdown = on_shutdown
    redis_settings = RedisSettings.from_dsn(get_settings().redis_url)
    max_tries = 5
    keep_result = 0  # job results are not retained, unless a function above says otherwise
