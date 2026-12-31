from collections.abc import Awaitable, Callable
from unittest.mock import AsyncMock
from uuid import UUID
from zlib import compress, crc32

from anyio import CapacityLimiter, to_thread
from pytest import mark, param, raises
from pytest_mock import MockerFixture
from redis.asyncio import Redis
from sqlalchemy import select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.context import RequestContext
from src.core.errors import DomainError, ErrorCode
from src.core.security import PasswordHasher
from src.models.audit import AuditLog
from src.models.enums import Role, UserStatus
from src.models.profiles import TrainerProfile
from src.repositories.branding import BrandingRepository
from src.services.audit import AuditService
from src.services.factory import ServiceBuilder
from tests.fakes.storage import InMemoryObjectStorage
from tests.helpers import create_trainer, create_user, read

pytestmark = mark.integration

# Signature and the start of IHDR, or the extended WebP header: 64 x 64, padded.
_PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + (64).to_bytes(4) * 2 + b"0" * 100
_WEBP = (
    b"RIFF\x00\x00\x00\x00WEBPVP8X\x0a\x00\x00\x00" + bytes(4) + (63).to_bytes(3, "little") * 2
) + b"0" * 100
_SVG = b'<svg xmlns="http://www.w3.org/2000/svg"><script>a()</script><rect/></svg>'
# A side length measured to stall a browser; the file itself stays far under the byte cap.
_HUGE_SIDE = 20_000
# Flag bits of the extended WebP header.
_WEBP_ANIMATION = 0x02
_WEBP_ALPHA = 0x10


async def test__branding__update_changes_only_sent_fields_and_clears_null(
    builder: ServiceBuilder, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    trainer = await create_trainer(db_session, hasher)
    service = builder.branding()
    await service.update(trainer.id, {"website": "https://acme.test/", "address": "Main St 1"})

    view = await service.update(trainer.id, {"primary_colour": "#112233", "website": None})

    assert (view.primary_colour, view.website, view.address) == ("#112233", None, "Main St 1")
    assert await _audited_fields(db_session) == ["address,website", "primary_colour,website"]


def _png(*, width: int, height: int) -> bytes:
    """A complete, decodable 1-bit greyscale image."""
    header = width.to_bytes(4) + height.to_bytes(4) + bytes((1, 0, 0, 0, 0))
    rows = bytes((1 + (width + 7) // 8) * height)
    chunks = ((b"IHDR", header), (b"IDAT", compress(rows)), (b"IEND", b""))
    return b"\x89PNG\r\n\x1a\n" + b"".join(_chunk(kind, body) for kind, body in chunks)


def _chunk(kind: bytes, body: bytes) -> bytes:
    checksum = crc32(kind + body)
    return len(body).to_bytes(4) + kind + body + checksum.to_bytes(4)


def _png_with(*extra: tuple[bytes, bytes]) -> bytes:
    """A 64 x 64 PNG with further chunks between IHDR and IDAT."""
    still = _png(width=64, height=64)
    after_header = 8 + 25  # signature, then the IHDR chunk
    chunks = b"".join(_chunk(kind, body) for kind, body in extra)
    return still[:after_header] + chunks + still[after_header:]


def _animation_control(*, frames: int) -> tuple[bytes, bytes]:
    return b"acTL", frames.to_bytes(4) + bytes(4)  # frame count, then loop forever


def _frame_control() -> tuple[bytes, bytes]:
    sides = (64).to_bytes(4) * 2
    return b"fcTL", bytes(4) + sides + bytes(8) + (1).to_bytes(2) + (10).to_bytes(2) + bytes(2)


def _webp_header(*, width: int, height: int) -> bytes:
    """Container and extended header only: they declare the canvas, with no image data."""
    canvas = (width - 1).to_bytes(3, "little") + (height - 1).to_bytes(3, "little")
    chunk = b"VP8X" + (10).to_bytes(4, "little") + bytes(4) + canvas
    return b"RIFF" + (4 + len(chunk)).to_bytes(4, "little") + b"WEBP" + chunk


def _extended_webp(*, flags: int, chunks: tuple[tuple[bytes, bytes], ...]) -> bytes:
    """A 64 x 64 extended WebP container; the frame payloads are not decodable."""
    canvas = (63).to_bytes(3, "little") * 2
    header = (b"VP8X", bytes((flags, 0, 0, 0)) + canvas)
    body = b"WEBP" + b"".join(
        kind + len(data).to_bytes(4, "little") + data + bytes(len(data) % 2)
        for kind, data in (header, *chunks)
    )
    return b"RIFF" + len(body).to_bytes(4, "little") + body


@mark.parametrize(
    ("content_type", "data"), [("image/png", _PNG), ("image/webp", _WEBP)], ids=["png", "webp"]
)
async def test__branding__confirm_logo_publishes_validated_raster(
    content_type: str,
    data: bytes,
    builder: ServiceBuilder,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    object_storage: InMemoryObjectStorage,
) -> None:
    trainer = await create_trainer(db_session, hasher)
    first = await _uploaded(builder, object_storage, trainer.id, data, content_type)
    await builder.branding().confirm_logo(trainer.id, first)
    second = await _uploaded(builder, object_storage, trainer.id, data, content_type)

    view = await builder.branding().confirm_logo(trainer.id, second)

    [published] = object_storage.objects
    assert view.logo_url == object_storage.url_for(published)
    assert published.startswith(_published_stem(second))
    assert object_storage.objects[published] == data


async def test__branding__confirm_logo_stores_sanitised_svg(
    builder: ServiceBuilder,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    object_storage: InMemoryObjectStorage,
) -> None:
    trainer = await create_trainer(db_session, hasher)
    key = await _uploaded(builder, object_storage, trainer.id, _SVG, "image/svg+xml")

    await builder.branding().confirm_logo(trainer.id, key)

    [published] = object_storage.objects.values()
    assert b"script" not in published
    assert b"rect" in published


async def test__branding__confirm_logo_retry_returns_the_same_result(
    builder: ServiceBuilder,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    object_storage: InMemoryObjectStorage,
) -> None:
    trainer = await create_trainer(db_session, hasher)
    key = await _uploaded(builder, object_storage, trainer.id, _PNG)
    first = await builder.branding().confirm_logo(trainer.id, key)

    second = await builder.branding().confirm_logo(trainer.id, key)

    assert second == first


@mark.parametrize(
    ("data", "content_type", "is_infected"),
    [
        (b"not an image", "image/png", False),
        (_PNG + b"0" * (2 * 1024 * 1024), "image/png", False),
        (_PNG, "image/png", True),
        (b"<html/>", "image/svg+xml", False),
    ],
    ids=["wrong_magic", "oversize", "infected", "unsafe_svg"],
)
async def test__branding__confirm_logo_rejects_bad_uploads(
    data: bytes,
    content_type: str,
    is_infected: bool,
    builder: ServiceBuilder,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    object_storage: InMemoryObjectStorage,
) -> None:
    trainer = await create_trainer(db_session, hasher)
    key = await _uploaded(builder, object_storage, trainer.id, data, content_type)
    if is_infected:
        object_storage.infected.add(key)

    with raises(DomainError) as refused:
        await builder.branding().confirm_logo(trainer.id, key)

    assert refused.value.code is ErrorCode.UPLOAD_REJECTED
    assert object_storage.objects == {}
    assert (await builder.branding().get(trainer.id)).logo_url is None


@mark.parametrize(
    argnames=(
        "content_type",
        "data",
    ),
    argvalues=(
        param(
            "image/png",
            _png(width=_HUGE_SIDE, height=_HUGE_SIDE),
            id="png",
        ),
        param(
            "image/webp",
            _webp_header(width=_HUGE_SIDE, height=_HUGE_SIDE),
            id="webp",
        ),
    ),
)
async def test__branding__confirm_logo_rejects_huge_pixel_dimensions(
    content_type: str,
    data: bytes,
    builder: ServiceBuilder,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    object_storage: InMemoryObjectStorage,
) -> None:
    trainer = await create_trainer(db_session, hasher)
    key = await _uploaded(builder, object_storage, trainer.id, data, content_type)

    with raises(DomainError) as refused:
        await builder.branding().confirm_logo(trainer.id, key)

    assert refused.value.code is ErrorCode.UPLOAD_REJECTED
    assert object_storage.objects == {}


@mark.parametrize(
    ("width", "height", "is_accepted"),
    [(4_096, 4_096, True), (4_097, 1, False), (1, 4_097, False)],
    ids=["at_the_limit", "too_wide", "too_tall"],
)
async def test__branding__confirm_logo_limits_each_side(
    width: int,
    height: int,
    is_accepted: bool,
    builder: ServiceBuilder,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    object_storage: InMemoryObjectStorage,
) -> None:
    trainer = await create_trainer(db_session, hasher)
    data = _png(width=width, height=height)
    key = await _uploaded(builder, object_storage, trainer.id, data)

    try:
        await builder.branding().confirm_logo(trainer.id, key)
    except DomainError as exc:
        assert exc.code is ErrorCode.UPLOAD_REJECTED

    assert list(object_storage.objects.values()) == ([data] if is_accepted else [])


async def test__branding__confirm_logo_accepts_a_large_but_ordinary_png(
    builder: ServiceBuilder,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    object_storage: InMemoryObjectStorage,
) -> None:
    trainer = await create_trainer(db_session, hasher)
    data = _png(width=2_000, height=2_000)
    key = await _uploaded(builder, object_storage, trainer.id, data)

    await builder.branding().confirm_logo(trainer.id, key)

    assert list(object_storage.objects.values()) == [data]


@mark.parametrize(
    argnames=(
        "content_type",
        "data",
    ),
    argvalues=(
        param(
            "image/png",
            _png_with(_animation_control(frames=2), _frame_control()),
            id="png",
        ),
        param(
            "image/png",
            _png_with(
                (b"tEXt", b"Comment\x00" + b"x" * 70_000),
                _animation_control(frames=2),
                _frame_control(),
            ),
            id="png_control_after_a_long_chunk",
        ),
        param(
            "image/webp",
            _extended_webp(
                flags=_WEBP_ANIMATION,
                chunks=((b"ANIM", bytes(6)), (b"ANMF", bytes(24)), (b"ANMF", bytes(24))),
            ),
            id="webp",
        ),
        param(
            "image/webp",
            _extended_webp(
                flags=_WEBP_ANIMATION | _WEBP_ALPHA,
                chunks=((b"ANIM", bytes(6)), (b"ANMF", bytes(24))),
            ),
            id="webp_with_alpha",
        ),
    ),
)
async def test__branding__confirm_logo_rejects_animated_raster(
    content_type: str,
    data: bytes,
    builder: ServiceBuilder,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    object_storage: InMemoryObjectStorage,
) -> None:
    trainer = await create_trainer(db_session, hasher)
    key = await _uploaded(builder, object_storage, trainer.id, data, content_type)

    with raises(DomainError) as refused:
        await builder.branding().confirm_logo(trainer.id, key)

    assert refused.value.code is ErrorCode.UPLOAD_REJECTED
    assert object_storage.objects == {}


@mark.parametrize(
    argnames=(
        "content_type",
        "data",
    ),
    argvalues=(
        param(
            "image/png",
            _png_with((b"tEXt", b"Comment\x00not an acTL chunk")),
            id="png_naming_the_animation_chunk_in_text",
        ),
        param(
            "image/webp",
            _extended_webp(flags=_WEBP_ALPHA, chunks=((b"VP8L", bytes(10)),)),
            id="webp_extended_with_alpha",
        ),
    ),
)
async def test__branding__confirm_logo_accepts_still_extended_raster(
    content_type: str,
    data: bytes,
    builder: ServiceBuilder,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    object_storage: InMemoryObjectStorage,
) -> None:
    trainer = await create_trainer(db_session, hasher)
    key = await _uploaded(builder, object_storage, trainer.id, data, content_type)

    await builder.branding().confirm_logo(trainer.id, key)

    assert list(object_storage.objects.values()) == [data]


async def test__branding__confirm_logo_of_a_foreign_prefix_is_not_found(
    builder: ServiceBuilder,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    object_storage: InMemoryObjectStorage,
) -> None:
    owner = await create_trainer(db_session, hasher)
    other = await create_trainer(db_session, hasher, email="b@example.com", slug="beta")
    key = await _uploaded(builder, object_storage, owner.id, _PNG)

    with raises(DomainError) as refused:
        await builder.branding().confirm_logo(other.id, key)

    assert refused.value.code is ErrorCode.NOT_FOUND
    assert key in object_storage.objects


async def test__branding__confirm_logo_refused_on_save_removes_the_published_object(
    builder: ServiceBuilder,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    object_storage: InMemoryObjectStorage,
    mocker: MockerFixture,
) -> None:
    trainer = await create_trainer(db_session, hasher)
    key = await _uploaded(builder, object_storage, trainer.id, _PNG)
    write = object_storage.write

    async def _write_while_another_logo_lands(
        target: str, data: bytes, *, content_type: str
    ) -> None:
        await write(target, data, content_type=content_type)
        async with db_session.begin():
            await db_session.execute(update(TrainerProfile).values(logo_key="logos/other.png"))

    mocker.patch.object(object_storage, "write", side_effect=_write_while_another_logo_lands)

    with raises(DomainError) as refused:
        await builder.branding().confirm_logo(trainer.id, key)

    assert refused.value.code is ErrorCode.INVALID_STATE_TRANSITION
    assert list(object_storage.objects) == [key]


async def test__branding__confirm_logo_write_timeout_removes_the_published_object(
    builder: ServiceBuilder,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    object_storage: InMemoryObjectStorage,
    mocker: MockerFixture,
) -> None:
    trainer = await create_trainer(db_session, hasher)
    key = await _uploaded(builder, object_storage, trainer.id, _PNG)
    write = object_storage.write

    async def _write_then_time_out(target: str, data: bytes, *, content_type: str) -> None:
        await write(target, data, content_type=content_type)
        raise TimeoutError  # the store finished, the response never arrived

    mocker.patch.object(object_storage, "write", side_effect=_write_then_time_out)

    with raises(DomainError) as failed:
        await builder.branding().confirm_logo(trainer.id, key)

    assert failed.value.code is ErrorCode.NOT_AVAILABLE
    assert list(object_storage.objects) == [key]  # the upload stays, so the caller can retry
    assert (await builder.branding().get(trainer.id)).logo_url is None


@mark.parametrize(
    "error",
    [SQLAlchemyError("save failed"), ConnectionRefusedError("save failed")],
    ids=["sqlalchemy", "os_error"],  # asyncpg reports a lost connection as OSError
)
async def test__branding__confirm_logo_database_error_removes_the_published_object(
    error: Exception,
    builder: ServiceBuilder,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    object_storage: InMemoryObjectStorage,
    mocker: MockerFixture,
) -> None:
    trainer = await create_trainer(db_session, hasher)
    trainer_id = trainer.id  # the rollback expires the ORM object
    key = await _uploaded(builder, object_storage, trainer_id, _PNG)
    mocker.patch.object(AuditService, "record", side_effect=error)

    with raises(type(error)):
        await builder.branding().confirm_logo(trainer_id, key)

    assert list(object_storage.objects) == [key]
    assert (await builder.branding().get(trainer_id)).logo_url is None


@mark.parametrize(
    "cleanup_error",
    [SQLAlchemyError("cleanup failed"), ConnectionRefusedError("cleanup failed")],
    ids=["sqlalchemy", "os_error"],
)
async def test__branding__confirm_logo_failed_cleanup_keeps_the_original_error(
    cleanup_error: Exception,
    builder: ServiceBuilder,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    object_storage: InMemoryObjectStorage,
    mocker: MockerFixture,
) -> None:
    trainer = await create_trainer(db_session, hasher)
    key = await _uploaded(builder, object_storage, trainer.id, _PNG)
    mocker.patch.object(AuditService, "record", side_effect=SQLAlchemyError("save failed"))
    # The first locked read belongs to the save, the second to the cleanup.
    profile = await builder.branding().get(trainer.id)
    mocker.patch.object(
        BrandingRepository,
        "get_for_update",
        side_effect=[
            TrainerProfile(business_name=profile.business_name, slug=profile.slug),
            cleanup_error,
        ],
    )

    with raises(SQLAlchemyError, match="save failed"):
        await builder.branding().confirm_logo(trainer.id, key)

    assert any(name.startswith(_published_stem(key)) for name in object_storage.objects)


async def test__branding__confirm_logo_failed_parallel_confirm_keeps_the_pending_object(
    builder: ServiceBuilder,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    object_storage: InMemoryObjectStorage,
    mocker: MockerFixture,
) -> None:
    trainer = await create_trainer(db_session, hasher)
    trainer_id = trainer.id
    key = await _uploaded(builder, object_storage, trainer_id, _PNG)

    async def _second_confirm_times_out() -> None:
        with raises(DomainError):
            await builder.branding().confirm_logo(trainer_id, key)

    # The first confirm has written but not saved while the second one runs and fails.
    _interleave_writes(
        mocker, object_storage, during_first=_second_confirm_times_out, failing_call=2
    )

    view = await builder.branding().confirm_logo(trainer_id, key)

    assert view.logo_url in [object_storage.url_for(name) for name in object_storage.objects]


async def test__branding__confirm_logo_failure_keeps_the_logo_a_parallel_confirm_saved(
    builder: ServiceBuilder,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    object_storage: InMemoryObjectStorage,
    mocker: MockerFixture,
) -> None:
    trainer = await create_trainer(db_session, hasher)
    trainer_id = trainer.id
    key = await _uploaded(builder, object_storage, trainer_id, _PNG)
    saved_urls: list[str | None] = []

    async def _second_confirm_saves() -> None:
        saved_urls.append((await builder.branding().confirm_logo(trainer_id, key)).logo_url)

    # The second confirm saves first, then the first one's write times out.
    _interleave_writes(mocker, object_storage, during_first=_second_confirm_saves, failing_call=1)

    with raises(DomainError) as failed:
        await builder.branding().confirm_logo(trainer_id, key)

    assert failed.value.code is ErrorCode.NOT_AVAILABLE
    assert (await builder.branding().get(trainer_id)).logo_url == saved_urls[0]
    assert saved_urls[0] in [object_storage.url_for(name) for name in object_storage.objects]


async def test__branding__parallel_confirms_of_one_upload_leave_one_published_object(
    builder: ServiceBuilder,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    object_storage: InMemoryObjectStorage,
    mocker: MockerFixture,
) -> None:
    trainer = await create_trainer(db_session, hasher)
    trainer_id = trainer.id
    key = await _uploaded(builder, object_storage, trainer_id, _PNG)
    saved_urls: list[str | None] = []

    async def _second_confirm_saves() -> None:
        saved_urls.append((await builder.branding().confirm_logo(trainer_id, key)).logo_url)

    _interleave_writes(mocker, object_storage, during_first=_second_confirm_saves, failing_call=0)

    view = await builder.branding().confirm_logo(trainer_id, key)

    assert [view.logo_url] == saved_urls
    assert [object_storage.url_for(name) for name in object_storage.objects] == saved_urls
    assert await _audited_fields(db_session) == ["logo_key"]


@mark.parametrize("step", ["describe", "scan", "read"])
async def test__branding__confirm_logo_overtaken_by_a_parallel_confirm_succeeds(
    step: str,
    builder: ServiceBuilder,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    object_storage: InMemoryObjectStorage,
    mocker: MockerFixture,
) -> None:
    trainer = await create_trainer(db_session, hasher)
    trainer_id = trainer.id
    key = await _uploaded(builder, object_storage, trainer_id, _PNG)
    original = getattr(object_storage, step)
    saved_urls: list[str | None] = []
    is_first_call = True

    async def _overtaken(*args: str, **kwargs: int) -> object:
        nonlocal is_first_call
        if is_first_call:
            is_first_call = False
            saved_urls.append((await builder.branding().confirm_logo(trainer_id, key)).logo_url)
        return await original(*args, **kwargs)

    mocker.patch.object(object_storage, step, side_effect=_overtaken)

    view = await builder.branding().confirm_logo(trainer_id, key)

    assert [view.logo_url] == saved_urls


async def test__branding__confirm_logo_of_a_vanished_upload_is_not_found(
    builder: ServiceBuilder,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    object_storage: InMemoryObjectStorage,
    mocker: MockerFixture,
) -> None:
    trainer = await create_trainer(db_session, hasher)
    key = await _uploaded(builder, object_storage, trainer.id, _PNG)
    mocker.patch.object(object_storage, "read", return_value=None)

    with raises(DomainError) as refused:
        await builder.branding().confirm_logo(trainer.id, key)

    assert refused.value.code is ErrorCode.NOT_FOUND


@mark.parametrize(
    "error",
    [SQLAlchemyError("re-read failed"), ConnectionRefusedError("re-read failed")],
    ids=["sqlalchemy", "os_error"],
)
@mark.parametrize(
    ("step", "outcome", "code"),
    [
        ("describe", None, ErrorCode.NOT_FOUND),
        ("scan", False, ErrorCode.UPLOAD_REJECTED),
        ("describe", TimeoutError(), ErrorCode.NOT_AVAILABLE),
    ],
    ids=["not_found", "rejected", "storage_timeout"],
)
async def test__branding__confirm_logo_failed_reread_keeps_the_original_error(
    step: str,
    outcome: bool | TimeoutError | None,
    code: ErrorCode,
    error: Exception,
    builder: ServiceBuilder,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    object_storage: InMemoryObjectStorage,
    mocker: MockerFixture,
) -> None:
    trainer = await create_trainer(db_session, hasher)
    key = await _uploaded(builder, object_storage, trainer.id, _PNG)
    mocker.patch.object(object_storage, step, side_effect=[outcome])
    reread = mocker.patch.object(BrandingRepository, "get_for_update", side_effect=error)

    with raises(DomainError) as refused:
        await builder.branding().confirm_logo(trainer.id, key)

    assert refused.value.code is code
    reread.assert_awaited_once()


async def test__branding__parses_at_most_two_svgs_at_a_time(
    builder: ServiceBuilder,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    object_storage: InMemoryObjectStorage,
    mocker: MockerFixture,
) -> None:
    trainer = await create_trainer(db_session, hasher)
    trainer_id = trainer.id
    keys = [
        await _uploaded(builder, object_storage, trainer_id, _SVG, "image/svg+xml")
        for _ in range(4)
    ]
    run_sync = to_thread.run_sync
    limiters: list[CapacityLimiter] = []

    async def _record(
        func: Callable[[bytes], bytes], data: bytes, *, limiter: CapacityLimiter
    ) -> bytes:
        limiters.append(limiter)
        return await run_sync(func, data, limiter=limiter)

    mocker.patch("src.services.branding.to_thread.run_sync", side_effect=_record)

    for key in keys:
        await builder.branding().confirm_logo(trainer_id, key)

    assert {(id(limiter), limiter.total_tokens) for limiter in limiters} == {(id(limiters[0]), 2)}


@mark.parametrize(
    "entry",
    ["not json", '{"unexpected": 1}', "[1]"],
    ids=["not_json", "other_fields", "not_object"],
)
async def test__branding__public_view_treats_an_unreadable_cache_entry_as_a_miss(
    entry: str,
    builder: ServiceBuilder,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    mocker: MockerFixture,
) -> None:
    await create_trainer(db_session, hasher)
    mocker.patch.object(Redis, "get", new_callable=AsyncMock, return_value=entry)

    view = await builder.branding().public_branding("acme")

    assert view.business_name == "Acme Tennis"


async def test__branding__public_view_is_cached_and_invalidated_on_update(
    builder: ServiceBuilder, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    trainer = await create_trainer(db_session, hasher)
    service = builder.branding()
    await service.public_branding("acme")
    async with db_session.begin():
        await db_session.execute(update(TrainerProfile).values(business_name="Changed"))

    cached = await service.public_branding("acme")
    await service.update(trainer.id, {"business_name": "Updated"})
    fresh = await service.public_branding("acme")

    assert (cached.business_name, fresh.business_name) == ("Acme Tennis", "Updated")


@mark.parametrize("slug", ["acme", "unknown"], ids=["inactive_trainer", "unknown_slug"])
async def test__branding__public_view_of_an_unavailable_trainer_is_not_found(
    slug: str, builder: ServiceBuilder, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    await create_trainer(db_session, hasher, status=UserStatus.INACTIVE)

    with raises(DomainError) as refused:
        await builder.branding().public_branding(slug)

    assert refused.value.code is ErrorCode.NOT_FOUND


async def test__branding__trainer_erasure_clears_fields_and_cache(
    builder: ServiceBuilder, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    admin = await create_user(db_session, hasher, email="a@example.com", role=Role.SUPER_ADMIN)
    trainer = await create_trainer(db_session, hasher)
    await builder.branding().update(
        trainer.id,
        {
            "primary_colour": "#112233",
            "secondary_colour": "#445566",
            "address": "Main St 1",
            "website": "https://acme.test/",
            "description": "Tennis",
        },
    )
    await builder.branding().public_branding("acme")

    await builder.admin().erase(
        admin_id=admin.id,
        user_id=trainer.id,
        reason=None,
        ctx=RequestContext(ip="192.0.2.1", ip_hash=None, ua_hash=None, request_id=None),
    )

    view = await builder.branding().get(trainer.id)
    assert (
        view.primary_colour,
        view.secondary_colour,
        view.address,
        view.website,
        view.description,
    ) == (None, None, None, None, None)
    with raises(DomainError):
        await builder.branding().public_branding("acme")


async def _uploaded(
    builder: ServiceBuilder,
    storage: InMemoryObjectStorage,
    trainer_id: UUID,
    data: bytes,
    content_type: str = "image/png",
) -> str:
    upload = await builder.branding().start_logo_upload(trainer_id, content_type, len(data))
    storage.put(upload.object_key, data)
    return upload.object_key


def _published_stem(upload_key: str) -> str:
    return upload_key.removeprefix("uploads/").rsplit(".", 1)[0] + "-"


def _interleave_writes(
    mocker: MockerFixture,
    storage: InMemoryObjectStorage,
    *,
    during_first: Callable[[], Awaitable[None]],
    failing_call: int,
) -> None:
    """Runs `during_first` inside the first write; write number `failing_call` times out."""
    write = storage.write
    calls = 0

    async def _write(target: str, data: bytes, *, content_type: str) -> None:
        nonlocal calls
        calls += 1
        call = calls
        await write(target, data, content_type=content_type)
        if call == 1:
            await during_first()
        if call == failing_call:
            raise TimeoutError

    mocker.patch.object(storage, "write", side_effect=_write)


async def _audited_fields(session: AsyncSession) -> list[str]:
    async def query(inner: AsyncSession) -> list[str]:
        rows = await inner.scalars(select(AuditLog).order_by(AuditLog.id))
        return [str(row.metadata_["fields"]) for row in rows if row.metadata_]

    return await read(session, query)
