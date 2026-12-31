from asyncio import Event, create_task, wait, wait_for
from collections.abc import Awaitable, Callable, Coroutine, Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from secrets import token_urlsafe
from uuid import UUID, uuid7

from fastapi import FastAPI
from fastapi.dependencies.models import Dependant
from fastapi.routing import iter_route_contexts
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.config import Settings
from src.core.context import RequestContext
from src.core.ports import JobName
from src.core.security import PasswordHasher, decrypt_delivery
from src.models.approvals import PurchaseApproval
from src.models.audit import AuditLog
from src.models.commerce import Event as CommerceEvent
from src.models.content import ContentItem
from src.models.enums import (
    ApprovalStatus,
    LinkSource,
    LinkStatus,
    Role,
    ShareLinkKind,
    UserStatus,
)
from src.models.identity import OneTimeToken, Profile, User
from src.models.profiles import (
    CoachProfile,
    PlayerProfile,
    ShareLink,
    TrainerPlayerLink,
    TrainerProfile,
)
from tests.conftest import STRONG_PASSWORD
from tests.fakes.queue import InMemoryJobQueue

_BLOCKED_SECONDS = 0.3
_TIMEOUT_SECONDS = 5


@dataclass(frozen=True)
class AppRoute:
    method: str
    path: str
    calls: tuple[object, ...]  # every dependency callable in the route's tree


def app_routes(app: FastAPI) -> list[AppRoute]:
    """One entry per (method, path) of the app. A route without a dependency tree has no calls."""
    # `app.routes` holds lazy router wrappers, so walking it directly would see no API route.
    return [
        AppRoute(method, context.path or "", calls)
        for context in iter_route_contexts(app.routes)
        for calls in (tuple(_dependency_calls(getattr(context, "dependant", None))),)
        for method in sorted(context.methods or {"ANY"})
        if method != "HEAD"
    ]


def _dependency_calls(dependant: Dependant | None) -> Iterator[object]:
    for child in dependant.dependencies if dependant else []:
        yield child.call
        yield from _dependency_calls(child)


async def create_user(
    session: AsyncSession,
    hasher: PasswordHasher,
    *,
    email: str = "player@example.com",
    password: str = STRONG_PASSWORD,
    role: Role = Role.PLAYER,
    status: UserStatus = UserStatus.ACTIVE,
    must_change_password: bool = False,
    email_verified: bool = False,
    username: str | None = None,
) -> User:
    user = User(
        id=uuid7(),
        email=email,
        username=username,
        password_hash=await hasher.hash(password),
        role=role,
        status=status,
        must_change_password=must_change_password,
        is_email_verified=email_verified,
    )
    async with session.begin():
        session.add(user)
        await session.flush()  # no ORM relationship, so order the FK parent first
        session.add(Profile(user_id=user.id, first_name="Test", last_name="User", timezone="UTC"))
    return user


async def create_admin(
    session: AsyncSession, hasher: PasswordHasher, *, email: str = "admin@example.com"
) -> User:
    return await create_user(
        session, hasher, email=email, role=Role.SUPER_ADMIN, email_verified=True
    )


def make_ctx(request_id: str = "req-00000001") -> RequestContext:
    return RequestContext(ip="127.0.0.1", ip_hash="ip-hash", ua_hash=None, request_id=request_id)


async def read[T](session: AsyncSession, query: Callable[[AsyncSession], Awaitable[T]]) -> T:
    """Run a read inside begin() so autobegin never blocks a later service transaction."""
    async with session.begin():
        return await query(session)


def at(base: datetime, **delta: int) -> datetime:
    return base + timedelta(**delta)


async def sent_ott_id(queue: InMemoryJobQueue, job: JobName) -> UUID:
    return UUID(
        str(next(item for item in reversed(queue.sent) if item.job is job).kwargs["ott_id"])
    )


async def delivery_ciphertext_of(session: AsyncSession, ott_id: UUID) -> bytes | None:
    """Fresh column read (a column select bypasses the identity map)."""

    async def query(inner: AsyncSession) -> bytes | None:
        statement = select(OneTimeToken.delivery_ciphertext).where(OneTimeToken.id == ott_id)
        return (await inner.execute(statement)).scalar_one()

    return await read(session, query)


async def reveal_token(
    session: AsyncSession, settings: Settings, queue: InMemoryJobQueue, job: JobName
) -> str:
    """What the email job would put in the link: decrypt the latest queued row's token."""
    ott_id = await sent_ott_id(queue, job)
    blob = await delivery_ciphertext_of(session, ott_id)
    assert blob is not None
    token = decrypt_delivery(
        settings.delivery_encryption_key.get_secret_value(), blob, row_id=ott_id
    )
    assert token is not None
    return token


async def create_trainer(
    session: AsyncSession,
    hasher: PasswordHasher,
    *,
    email: str = "trainer@example.com",
    slug: str = "acme",
    business_name: str = "Acme Tennis",
    status: UserStatus = UserStatus.ACTIVE,
) -> User:
    trainer = await create_user(
        session, hasher, email=email, role=Role.TRAINER, status=status, email_verified=True
    )
    async with session.begin():
        session.add(TrainerProfile(user_id=trainer.id, business_name=business_name, slug=slug))
    return trainer


async def create_coach(
    session: AsyncSession,
    hasher: PasswordHasher,
    trainer: User,
    *,
    email: str = "coach@example.com",
    is_active: bool = True,
) -> tuple[User, CoachProfile]:
    coach = await create_user(session, hasher, email=email, role=Role.COACH, email_verified=True)
    row = CoachProfile(id=uuid7(), user_id=coach.id, trainer_id=trainer.id, is_active=is_active)
    async with session.begin():
        session.add(row)
    return coach, row


async def create_player_profile(
    session: AsyncSession,
    owner: User,
    *,
    display_name: str = "Alex Doe",
    is_dependent: bool = False,
    login_user: User | None = None,
    birth_date: date | None = None,
) -> PlayerProfile:
    profile = PlayerProfile(
        id=uuid7(),
        owner_user_id=owner.id,
        login_user_id=login_user.id if login_user else None,
        display_name=display_name,
        birth_date=birth_date,
        is_dependent=is_dependent,
    )
    async with session.begin():
        session.add(profile)
    return profile


async def link_player(
    session: AsyncSession,
    trainer: User,
    profile: PlayerProfile,
    *,
    status: LinkStatus = LinkStatus.ACTIVE,
    linked_at: datetime,
) -> TrainerPlayerLink:
    link = TrainerPlayerLink(
        id=uuid7(),
        trainer_id=trainer.id,
        player_profile_id=profile.id,
        source=LinkSource.PARENT,
        linked_at=linked_at,
        status=status,
    )
    async with session.begin():
        session.add(link)
    return link


async def create_approval(
    session: AsyncSession,
    trainer: User,
    profile: PlayerProfile,
    *,
    requested_at: datetime,
    status: ApprovalStatus = ApprovalStatus.PENDING,
    parent_note: str | None = None,
) -> PurchaseApproval:
    approval = PurchaseApproval(
        id=uuid7(),
        player_profile_id=profile.id,
        parent_user_id=profile.owner_user_id,
        trainer_id=trainer.id,
        subject_type="event",
        subject_id=uuid7(),
        amount_cents=100,
        status=status,
        requested_at=requested_at,
        expires_at=requested_at + timedelta(hours=48),
        parent_note=parent_note,
    )
    async with session.begin():
        session.add(approval)
    return approval


async def create_share_link(
    session: AsyncSession,
    trainer: User,
    *,
    kind: ShareLinkKind = ShareLinkKind.PLAYER_STATIC,
    target_email: str | None = None,
    expires_at: datetime | None = None,
    use_count: int = 0,
    is_active: bool = True,
) -> ShareLink:
    coach_only = kind is ShareLinkKind.COACH_UNIQUE
    if coach_only:
        # ck_share_links_kind_shape: a coach link needs a target and an expiry.
        target_email = target_email or "invitee@example.com"
        expires_at = expires_at or datetime.now(UTC) + timedelta(days=7)
    link = ShareLink(
        id=uuid7(),
        code=token_urlsafe(16),
        trainer_id=trainer.id,
        created_by=trainer.id,
        kind=kind,
        target_email=target_email,
        expires_at=expires_at,
        max_uses=1 if coach_only else None,
        use_count=use_count,
        is_active=is_active,
    )
    async with session.begin():
        session.add(link)
    return link


async def text_columns_containing(session: AsyncSession, needle: str) -> list[str]:
    """`table.column` names whose text, citext or jsonb value contains `needle`, any case."""

    async def scan(inner: AsyncSession) -> list[str]:
        columns = (
            await inner.execute(
                text(
                    "SELECT table_name, column_name FROM information_schema.columns "
                    "WHERE table_schema = 'public' AND table_name <> 'alembic_version' "
                    "AND (data_type IN ('text', 'character varying', 'jsonb') "
                    "OR udt_name = 'citext')"
                )
            )
        ).all()
        found: list[str] = []
        for table, column in columns:
            hit = await inner.execute(
                text(f'SELECT 1 FROM "{table}" WHERE "{column}"::text ILIKE :needle LIMIT 1'),  # noqa: S608
                {"needle": f"%{needle}%"},
            )
            if hit.first() is not None:
                found.append(f"{table}.{column}")
        return found

    return await read(session, scan)


async def interleave(
    writer: Coroutine[object, object, object],
    other: Coroutine[object, object, object],
    *,
    reached: Event,
    release: Event,
) -> None:
    """Writer up to its pause, `other` for as long as it can run, then the rest of the writer."""
    writer_task = create_task(writer)
    await wait_for(reached.wait(), _TIMEOUT_SECONDS)
    other_task = create_task(other)
    await wait({other_task}, timeout=_BLOCKED_SECONDS)
    release.set()
    for task in (writer_task, other_task):
        await wait_for(task, _TIMEOUT_SECONDS)


async def create_event(
    session: AsyncSession,
    trainer: User,
    *,
    starts_at: datetime,
    price_cents: int | None = 2500,
    token_price: int | None = None,
) -> CommerceEvent:
    """One hour long. A token price replaces the money price."""
    event = CommerceEvent(
        id=uuid7(),
        trainer_id=trainer.id,
        title="Junior drills",
        starts_at=starts_at,
        ends_at=starts_at + timedelta(hours=1),
        timezone="UTC",
        price_cents=None if token_price else price_cents,
        token_price=token_price,
    )
    async with session.begin():
        session.add(event)
    return event


async def audit_rows(session: AsyncSession, action: str) -> list[AuditLog]:
    async with session.begin():
        result = await session.execute(select(AuditLog).where(AuditLog.action == action))
    return list(result.scalars())


async def create_content(session: AsyncSession, trainer: User, *, title: str) -> ContentItem:
    item = ContentItem(id=uuid7(), trainer_id=trainer.id, title=title, body="Text")
    async with session.begin():
        session.add(item)
    return item
