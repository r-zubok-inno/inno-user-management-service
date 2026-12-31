from asyncio import create_task, sleep, wait_for

from pytest import mark
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from src.core.config import Settings
from src.core.ports import JobName
from src.core.security import PasswordHasher
from src.models.identity import OneTimeToken
from src.repositories.users import UserRepository
from src.services.factory import ServiceBuilder, ServiceDeps
from tests.conftest import STRONG_PASSWORD
from tests.fakes.queue import InMemoryJobQueue
from tests.helpers import create_user, make_ctx, reveal_token, sent_ott_id

pytestmark = mark.integration

_BLOCKED_SECONDS = 0.3
_TIMEOUT_SECONDS = 5
_EMAIL = "player@example.com"
_JOBS = {
    "password_reset": JobName.SEND_PASSWORD_RESET,
    "verify_email": JobName.SEND_VERIFICATION_EMAIL,
    "email_change": JobName.SEND_EMAIL_CHANGE,
}


@mark.parametrize("flow", sorted(_JOBS))
async def test__confirm_flows__lock_the_user_before_the_token(
    flow: str,
    migrated_engine: AsyncEngine,
    clean_committed_data: None,
    hasher: PasswordHasher,
    service_deps: ServiceDeps,
    job_queue: InMemoryJobQueue,
    settings: Settings,
) -> None:
    async with (
        AsyncSession(migrated_engine, expire_on_commit=False) as session,
        AsyncSession(migrated_engine, expire_on_commit=False) as holder,
        AsyncSession(migrated_engine, expire_on_commit=False) as probe,
    ):
        user = await create_user(session, hasher, email=_EMAIL)
        builder = ServiceBuilder(session=session, queue=job_queue, deps=service_deps)
        if flow == "password_reset":
            await builder.auth().request_password_reset(_EMAIL)
        elif flow == "verify_email":
            await builder.auth().resend_verification(user.id)
        else:
            await builder.email_change().request(
                user_id=user.id,
                new_email="new@example.com",
                current_password=STRONG_PASSWORD,
                ctx=make_ctx(),
            )
        token = await reveal_token(session, settings, job_queue, _JOBS[flow])
        ott_id = await sent_ott_id(job_queue, _JOBS[flow])
        confirms = {
            "password_reset": lambda: builder.auth().confirm_password_reset(
                token, "another-strong-passphrase-77"
            ),
            "verify_email": lambda: builder.auth().verify_email(token),
            "email_change": lambda: builder.email_change().confirm(token, make_ctx()),
        }

        async with holder.begin():
            assert await UserRepository(holder).get_for_update(user.id) is not None
            confirm = create_task(confirms[flow]())
            await sleep(_BLOCKED_SECONDS)
            assert not confirm.done()
            async with probe.begin():  # raises LockNotAvailable if the token row is held
                await probe.execute(
                    select(OneTimeToken.id)
                    .where(OneTimeToken.id == ott_id)
                    .with_for_update(nowait=True)
                )
        await wait_for(confirm, _TIMEOUT_SECONDS)


@mark.parametrize("flow", ["password_reset", "verify_email"])
async def test__token_reissue__locks_the_user_before_the_old_token(
    flow: str,
    migrated_engine: AsyncEngine,
    clean_committed_data: None,
    hasher: PasswordHasher,
    service_deps: ServiceDeps,
    job_queue: InMemoryJobQueue,
) -> None:
    """A reissue inserts a row that references the user, so token -> user would deadlock."""
    async with (
        AsyncSession(migrated_engine, expire_on_commit=False) as session,
        AsyncSession(migrated_engine, expire_on_commit=False) as holder,
        AsyncSession(migrated_engine, expire_on_commit=False) as probe,
    ):
        user = await create_user(session, hasher, email=_EMAIL)
        builder = ServiceBuilder(session=session, queue=job_queue, deps=service_deps)
        reissues = {
            "password_reset": lambda: builder.auth().request_password_reset(_EMAIL),
            "verify_email": lambda: builder.auth().resend_verification(user.id),
        }
        await reissues[flow]()
        ott_id = await sent_ott_id(job_queue, _JOBS[flow])

        async with holder.begin():
            assert await UserRepository(holder).get_for_update(user.id) is not None
            reissue = create_task(reissues[flow]())
            await sleep(_BLOCKED_SECONDS)
            assert not reissue.done()
            async with probe.begin():
                await probe.execute(
                    select(OneTimeToken.id)
                    .where(OneTimeToken.id == ott_id)
                    .with_for_update(nowait=True)
                )
        await wait_for(reissue, _TIMEOUT_SECONDS)


async def test__password_reset_request__skips_an_address_changed_while_waiting_for_the_lock(
    migrated_engine: AsyncEngine,
    clean_committed_data: None,
    hasher: PasswordHasher,
    service_deps: ServiceDeps,
    job_queue: InMemoryJobQueue,
) -> None:
    async with (
        AsyncSession(migrated_engine, expire_on_commit=False) as session,
        AsyncSession(migrated_engine, expire_on_commit=False) as holder,
    ):
        user = await create_user(session, hasher, email=_EMAIL)
        builder = ServiceBuilder(session=session, queue=job_queue, deps=service_deps)

        async with holder.begin():
            locked = await UserRepository(holder).get_for_update(user.id)
            assert locked is not None
            reset = create_task(builder.auth().request_password_reset(_EMAIL))
            await sleep(_BLOCKED_SECONDS)
            assert not reset.done()
            locked.email = "new@example.com"
        await wait_for(reset, _TIMEOUT_SECONDS)

        assert job_queue.sent == []
