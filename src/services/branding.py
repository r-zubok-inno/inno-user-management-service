"""Trainer branding (FR-053). Only validated bytes ever reach a public key."""

from collections.abc import Mapping
from dataclasses import asdict, dataclass
from datetime import timedelta
from json import dumps, loads
from re import compile as compile_pattern
from uuid import UUID, uuid4

from anyio import CapacityLimiter, to_thread
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError
from structlog import get_logger

from src.core.errors import DomainError, ErrorCode
from src.core.images import is_animated, matches_magic, pixel_size
from src.core.ports import ObjectStorage, PresignedUpload
from src.core.svg import UnsafeSvgError, sanitise_svg
from src.db.session import UnitOfWork
from src.models.profiles import TrainerProfile
from src.repositories.branding import BrandingRepository
from src.repositories.users import UserRepository
from src.services.audit import AuditService
from src.services.storage_calls import discard_object, storage_call

MAX_LOGO_BYTES = 2 * 1024 * 1024
# The byte cap does not bound decoding: a small file can declare gigabytes of pixels.
MAX_LOGO_SIDE = 4_096
_UPLOAD_TTL = timedelta(minutes=10)
_CACHE_SECONDS = 300
# Per process: parsing one 2 MiB SVG can take about 190 MB.
_SVG_LIMITER = CapacityLimiter(2)
_EXTENSIONS = {"image/png": "png", "image/svg+xml": "svg", "image/webp": "webp"}
_CONTENT_TYPES = {extension: content_type for content_type, extension in _EXTENSIONS.items()}
_OBJECT_NAME = compile_pattern(r"([0-9a-f]{32})\.(png|svg|webp)")
_EDITABLE = frozenset(
    ("business_name", "primary_colour", "secondary_colour", "address", "website", "description")
)
_logger = get_logger(__name__)


@dataclass(frozen=True)
class BrandingView:
    business_name: str
    slug: str
    logo_url: str | None
    primary_colour: str | None
    secondary_colour: str | None
    address: str | None
    website: str | None
    description: str | None


@dataclass(frozen=True)
class PublicBrandingView:
    business_name: str
    logo_url: str | None
    primary_colour: str | None
    secondary_colour: str | None


@dataclass(frozen=True)
class LogoUpload:
    object_key: str
    presigned: PresignedUpload


class BrandingService:
    def __init__(
        self,
        *,
        uow: UnitOfWork,
        branding: BrandingRepository,
        users: UserRepository,
        storage: ObjectStorage,
        redis: Redis,
        audit: AuditService,
    ) -> None:
        self._uow = uow
        self._branding = branding
        self._users = users
        self._storage = storage
        self._redis = redis
        self._audit = audit

    async def get(self, trainer_id: UUID) -> BrandingView:
        async with self._uow.begin():
            return self._view(await self._profile(trainer_id))

    async def update(
        self,
        trainer_id: UUID,
        changes: Mapping[str, str | None],
        *,
        act_user_id: UUID | None = None,
    ) -> BrandingView:
        """`changes` holds only the fields the request sent; None clears one."""
        async with self._uow.begin():
            profile = await self._locked(trainer_id)
            changed = sorted(name for name in changes if name in _EDITABLE)
            for name in changed:
                setattr(profile, name, changes[name])
            if changed:
                self._record(trainer_id, changed, act_user_id)
            view = self._view(profile)
        await self.forget_public(view.slug)
        return view

    async def start_logo_upload(
        self, trainer_id: UUID, content_type: str, size_bytes: int
    ) -> LogoUpload:
        object_key = f"{_upload_prefix(trainer_id)}{uuid4().hex}.{_EXTENSIONS[content_type]}"
        async with storage_call():
            presigned = await self._storage.presign_upload(
                key=object_key,
                content_type=content_type,
                size_bytes=size_bytes,
                expires_in=_UPLOAD_TTL,
            )
        return LogoUpload(object_key, presigned)

    async def confirm_logo(
        self, trainer_id: UUID, object_key: str, *, act_user_id: UUID | None = None
    ) -> BrandingView:
        """Validated bytes are written to a public key; the upload itself is never served."""
        upload_name, extension = _parse_upload_key(trainer_id, object_key)
        # Every key published from this upload starts like this; the rest is per attempt, so a
        # failed attempt can only ever remove its own object.
        upload_stem = f"logos/{trainer_id}/{upload_name}-"
        published_key = f"{upload_stem}{uuid4().hex}.{extension}"
        async with self._uow.begin():
            current = await self._profile(trainer_id)
        if current.logo_key is not None and current.logo_key.startswith(upload_stem):
            return self._view(current)  # retry of a confirmed upload
        # Copied now: the locked re-read below refreshes this same ORM object.
        key_before_checks = current.logo_key
        try:
            data = await self._validated_bytes(object_key, extension)
        except DomainError:
            # A parallel confirm may have published this upload and deleted it meanwhile.
            published = await self._published_view(trainer_id, upload_stem)
            if published is None:
                raise
            return published
        try:
            async with storage_call():
                await self._storage.write(
                    published_key, data, content_type=_CONTENT_TYPES[extension]
                )
            view, is_saved = await self._save_logo(
                trainer_id, published_key, upload_stem, key_before_checks, act_user_id
            )
        except DomainError, SQLAlchemyError, OSError:  # asyncpg: a lost connection is OSError
            # A write that timed out may still have reached the store.
            await self._discard_unreferenced(trainer_id, published_key)
            raise
        if not is_saved:  # a parallel confirm of this upload published it first
            await discard_object(self._storage, published_key)
            return view
        await discard_object(self._storage, object_key)
        if key_before_checks is not None:
            await discard_object(self._storage, key_before_checks)
        await self.forget_public(view.slug)
        return view

    async def public_branding(self, slug: str) -> PublicBrandingView:
        cached = await self._cached(slug)
        if cached is not None:
            return cached
        async with self._uow.begin():
            profile = await self._branding.active_by_slug(slug)
        if profile is None:
            raise _not_found()  # misses are not cached
        view = PublicBrandingView(
            profile.business_name,
            self._logo_url(profile.logo_key),
            profile.primary_colour,
            profile.secondary_colour,
        )
        await self._store(slug, view)
        return view

    async def forget_public(self, slug: str) -> None:
        """Best effort: the cache TTL bounds staleness."""
        try:
            await self._redis.delete(_cache_key(slug))
        except RedisError:
            _logger.warning("branding.invalidate_failed", slug=slug)

    async def _save_logo(
        self,
        trainer_id: UUID,
        published_key: str,
        upload_stem: str,
        key_before_checks: str | None,
        act_user_id: UUID | None,
    ) -> tuple[BrandingView, bool]:
        """False means this upload is already the logo, so nothing was changed."""
        async with self._uow.begin():
            profile = await self._locked(trainer_id)
            if profile.logo_key is not None and profile.logo_key.startswith(upload_stem):
                return self._view(profile), False
            if profile.logo_key != key_before_checks:
                raise DomainError(
                    ErrorCode.INVALID_STATE_TRANSITION, "The logo changed during this request."
                )
            profile.logo_key = published_key
            self._record(trainer_id, ["logo_key"], act_user_id)
            return self._view(profile), True

    async def _published_view(self, trainer_id: UUID, upload_stem: str) -> BrandingView | None:
        """The view if this upload is the logo by now, read fresh from the database.

        None also when it cannot be read: the caller then reports the failure it already has.
        """
        try:
            async with self._uow.begin():
                profile = await self._branding.get_for_update(trainer_id)
                if profile is None or not (profile.logo_key or "").startswith(upload_stem):
                    return None
                return self._view(profile)
        except (SQLAlchemyError, OSError) as exc:
            _logger.warning(
                "branding.reread_failed", trainer_id=str(trainer_id), error_type=type(exc).__name__
            )
            return None

    async def _discard_unreferenced(self, trainer_id: UUID, published_key: str) -> None:
        """A failed publish must not leave a public object behind, unless it is the live one."""
        try:
            async with self._uow.begin():
                profile = await self._branding.get_for_update(trainer_id)
                is_live = profile is not None and profile.logo_key == published_key
        except (SQLAlchemyError, OSError) as exc:
            # Unknown whether it is live, so keep it; the caller's error must not be replaced.
            _logger.warning(
                "branding.cleanup_skipped", object_key=published_key, error_type=type(exc).__name__
            )
            return
        if not is_live:
            await discard_object(self._storage, published_key)

    async def _validated_bytes(self, object_key: str, extension: str) -> bytes:
        async with storage_call():
            stored = await self._storage.describe(object_key)
        if stored is None:
            raise _not_found()
        data: bytes | None = None
        if stored.size_bytes <= MAX_LOGO_BYTES:
            async with storage_call():
                is_clean = await self._storage.scan(object_key)
            if is_clean:
                async with storage_call():
                    data = await self._storage.read(object_key, max_bytes=MAX_LOGO_BYTES)
                if data is None:
                    raise _not_found()  # gone since `describe`, so not a rejected file
        if data is not None:
            data = await _checked(data, extension)
        if data is None:
            await discard_object(self._storage, object_key)
            raise DomainError(ErrorCode.UPLOAD_REJECTED, "The uploaded file was rejected.")
        return data

    async def _profile(self, trainer_id: UUID) -> TrainerProfile:
        profile = await self._branding.get(trainer_id)
        if profile is None:
            raise _not_found()
        return profile

    async def _locked(self, trainer_id: UUID) -> TrainerProfile:
        """Trainer user FOR SHARE first: erasure takes that row FOR UPDATE (R-02)."""
        if not await self._users.lock_active_trainer_for_share(trainer_id):
            raise _not_found()
        profile = await self._branding.get_for_update(trainer_id)
        if profile is None:
            raise _not_found()
        return profile

    async def _cached(self, slug: str) -> PublicBrandingView | None:
        try:
            raw = await self._redis.get(_cache_key(slug))
        except RedisError:
            _logger.warning("branding.cache_read_failed", slug=slug)
            return None
        if raw is None:
            return None
        try:
            return PublicBrandingView(**loads(raw))
        except ValueError, TypeError:  # not JSON, or written with other fields
            _logger.warning("branding.cache_entry_unreadable", slug=slug)
            return None

    async def _store(self, slug: str, view: PublicBrandingView) -> None:
        try:
            await self._redis.set(_cache_key(slug), dumps(asdict(view)), ex=_CACHE_SECONDS)
        except RedisError:
            _logger.warning("branding.cache_write_failed", slug=slug)

    def _view(self, profile: TrainerProfile) -> BrandingView:
        return BrandingView(
            business_name=profile.business_name,
            slug=profile.slug,
            logo_url=self._logo_url(profile.logo_key),
            primary_colour=profile.primary_colour,
            secondary_colour=profile.secondary_colour,
            address=profile.address,
            website=profile.website,
            description=profile.description,
        )

    def _logo_url(self, logo_key: str | None) -> str | None:
        return self._storage.url_for(logo_key) if logo_key else None

    def _record(self, trainer_id: UUID, changed: list[str], act_user_id: UUID | None) -> None:
        self._audit.record(
            "trainer.branding_updated",
            actor_user_id=trainer_id,
            act_user_id=act_user_id,
            target_type="trainer",
            target_id=trainer_id,
            metadata={"fields": ",".join(changed)},
        )


async def _checked(data: bytes, extension: str) -> bytes | None:
    if extension != "svg":
        return data if _is_acceptable_raster(data, extension) else None
    try:
        # CPU and memory bound, so it runs off the loop and only a few at a time.
        return await to_thread.run_sync(sanitise_svg, data, limiter=_SVG_LIMITER)
    except UnsafeSvgError:
        return None


def _is_acceptable_raster(data: bytes, extension: str) -> bool:
    if not matches_magic(data[:16], extension) or is_animated(data, extension):
        return False
    size = pixel_size(data, extension)
    return size is not None and max(size) <= MAX_LOGO_SIDE


def _upload_prefix(trainer_id: UUID) -> str:
    return f"uploads/logos/{trainer_id}/"


def _parse_upload_key(trainer_id: UUID, object_key: str) -> tuple[str, str]:
    """Name and extension of a key issued to this trainer; anything else is reported as missing."""
    prefix = _upload_prefix(trainer_id)
    found = _OBJECT_NAME.fullmatch(object_key.removeprefix(prefix))
    if not object_key.startswith(prefix) or found is None:
        raise _not_found()
    return found.group(1), found.group(2)


def _cache_key(slug: str) -> str:
    return f"public_branding:{slug}"


def _not_found() -> DomainError:
    return DomainError(ErrorCode.NOT_FOUND, "Not found.")
