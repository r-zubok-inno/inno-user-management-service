from dataclasses import dataclass
from datetime import timedelta
from re import compile as compile_pattern
from secrets import token_urlsafe
from uuid import UUID, uuid7

from src.core.context import RequestContext
from src.core.errors import DomainError, ErrorCode
from src.core.pagination import Cursor, PageRequest, build_page
from src.core.ports import Clock, ObjectStorage
from src.db.session import UnitOfWork
from src.models.enums import ShareLinkEventKind, ShareLinkKind
from src.models.profiles import ShareLink, ShareLinkEvent
from src.repositories.coaches import CoachRepository
from src.repositories.share_links import ShareLinkRepository
from src.repositories.users import UserRepository

_CODE_BYTES = 16  # token_urlsafe(16) is 22 characters (BR-013)
_CODE_SHAPE = compile_pattern(r"[A-Za-z0-9_-]{1,32}")
_COACH_LINK_TTL = timedelta(days=7)


@dataclass(frozen=True)
class SharePreview:
    trainer_business_name: str
    trainer_slug: str
    logo_url: str | None
    kind: ShareLinkKind


class ShareLinkService:
    def __init__(
        self,
        *,
        uow: UnitOfWork,
        links: ShareLinkRepository,
        coaches: CoachRepository,
        users: UserRepository,
        storage: ObjectStorage,
        clock: Clock,
    ) -> None:
        self._uow = uow
        self._links = links
        self._coaches = coaches
        self._users = users
        self._storage = storage
        self._clock = clock

    async def create(
        self,
        *,
        trainer_id: UUID,
        created_by: UUID,
        kind: ShareLinkKind,
        target_email: str | None,
    ) -> ShareLink:
        """The caller guarantees that `target_email` is set for coach links only."""
        coach = kind is ShareLinkKind.COACH_UNIQUE
        async with self._uow.begin():
            if not await self._users.lock_active_trainer_for_share(trainer_id):  # R-02
                raise _not_found()
            if target_email is not None and await self._coaches.is_active_coach_email(target_email):
                raise DomainError(
                    ErrorCode.COACH_ALREADY_ASSIGNED, "That user is already an active coach."
                )
            link = ShareLink(
                id=uuid7(),
                code=token_urlsafe(_CODE_BYTES),
                trainer_id=trainer_id,
                created_by=created_by,
                kind=kind,
                target_email=target_email,
                expires_at=self._clock.now() + _COACH_LINK_TTL if coach else None,
                max_uses=1 if coach else None,
            )
            self._links.add(link)
            await self._links.flush()
            await self._links.refresh(link)
        return link

    async def list_links(
        self,
        trainer_id: UUID,
        page: PageRequest,
        *,
        kind: ShareLinkKind | None = None,
        is_active: bool | None = None,
    ) -> tuple[list[ShareLink], str | None]:
        async with self._uow.begin():
            rows = await self._links.list_for_trainer(
                trainer_id, page, kind=kind, is_active=is_active
            )
        return build_page(rows, page.limit, key=lambda row: Cursor(row.created_at, row.id))

    async def deactivate(self, trainer_id: UUID, link_id: UUID) -> None:
        """Idempotent. Another tenant's link is reported as missing."""
        async with self._uow.begin():
            link = await self._links.get_for_trainer(trainer_id, link_id)
            if link is None:
                raise _not_found()
            link.is_active = False

    async def preview(self, code: str, ctx: RequestContext) -> SharePreview:
        """One error for every unusable code, so the answer is not an oracle."""
        if not is_code_shaped(code):
            raise _invalid_link()
        async with self._uow.begin():
            now = self._clock.now()
            found = await self._links.find_redeemable(code, now=now)
            if found is None:
                raise _invalid_link()
            self._links.add_event(
                ShareLinkEvent(
                    id=uuid7(),
                    share_link_id=found.link.id,
                    kind=ShareLinkEventKind.OPENED,
                    occurred_at=now,
                    ua_hash=ctx.ua_hash,
                    ip_hash=ctx.ip_hash,
                )
            )
        logo_key = found.trainer.logo_key
        return SharePreview(
            trainer_business_name=found.trainer.business_name,
            trainer_slug=found.trainer.slug,
            logo_url=self._storage.url_for(logo_key) if logo_key else None,
            kind=found.link.kind,
        )


def is_code_shaped(code: str) -> bool:
    """A code outside the alphabet cannot exist; a NUL byte would also fail in PostgreSQL."""
    return _CODE_SHAPE.fullmatch(code) is not None


def _not_found() -> DomainError:
    return DomainError(ErrorCode.NOT_FOUND, "Not found.")


def _invalid_link() -> DomainError:
    return DomainError(ErrorCode.SHARE_LINK_INVALID, "This link is not valid.")
