from asyncio import Barrier, CancelledError, Event, gather, sleep, wait_for
from datetime import timedelta
from re import fullmatch
from uuid import UUID

from pytest import mark, param, raises
from pytest_mock import MockerFixture
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from src.core.errors import DomainError, ErrorCode
from src.core.ports import ObjectStorageError
from src.core.security import PasswordHasher
from src.models.enums import UserStatus
from src.models.identity import User
from src.repositories.users import UserRepository
from src.services.factory import ServiceBuilder, ServiceDeps
from tests.fakes.clock import FrozenClock
from tests.fakes.queue import InMemoryJobQueue
from tests.fakes.storage import InMemoryObjectStorage
from tests.helpers import create_user

pytestmark = mark.integration

_PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 100
_JPEG = b"\xff\xd8\xff" + b"0" * 100
_WEBP = b"RIFF\x00\x00\x00\x00WEBP" + b"0" * 100
_MAX_BYTES = 5 * 1024 * 1024
_GUARD_SECONDS = 5
_TIMEOUT_CONSTANT = "src.services.storage_calls._STORAGE_TIMEOUT_SECONDS"


@mark.parametrize(
    ("content_type", "extension"),
    [("image/png", "png"), ("image/jpeg", "jpg"), ("image/webp", "webp")],
)
async def test__avatar__upload_url_issues_a_key_under_the_caller(
    content_type: str,
    extension: str,
    builder: ServiceBuilder,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    clock: FrozenClock,
) -> None:
    user = await create_user(db_session, hasher)

    upload = await builder.avatars().upload_url(user.id, content_type, 100)

    assert fullmatch(rf"avatars/{user.id}/[0-9a-f]{{32}}\.{extension}", upload.object_key)
    assert upload.presigned.expires_at == clock.now() + timedelta(minutes=10)


@mark.parametrize(
    ("content_type", "data"),
    [("image/png", _PNG), ("image/jpeg", _JPEG), ("image/webp", _WEBP)],
)
async def test__avatar__confirm_saves_the_key(
    content_type: str,
    data: bytes,
    builder: ServiceBuilder,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    object_storage: InMemoryObjectStorage,
) -> None:
    user = await create_user(db_session, hasher)
    key = await _uploaded(builder, object_storage, user, data, content_type=content_type)

    profile = await builder.avatars().confirm(user.id, key)

    assert profile.avatar_key == key


async def test__avatar__replacing_deletes_the_previous_object(
    builder: ServiceBuilder,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    object_storage: InMemoryObjectStorage,
) -> None:
    user = await create_user(db_session, hasher)
    first = await _uploaded(builder, object_storage, user, _PNG)
    await builder.avatars().confirm(user.id, first)
    second = await _uploaded(builder, object_storage, user, _PNG)

    await builder.avatars().confirm(user.id, second)
    await builder.avatars().confirm(user.id, second)  # a retry must not delete the live object

    assert object_storage.deleted == [first]
    assert second in object_storage.objects


@mark.parametrize(
    "data",
    [_JPEG, b"not an image", b"RIFF\x00\x00\x00\x00WAVE", _PNG + b"0" * _MAX_BYTES],
    ids=["type_mismatch", "text", "riff_not_webp", "too_large"],
)
async def test__avatar__rejected_object_is_deleted(
    data: bytes,
    builder: ServiceBuilder,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    object_storage: InMemoryObjectStorage,
) -> None:
    user = await create_user(db_session, hasher)
    key = await _uploaded(builder, object_storage, user, data)

    with raises(DomainError) as raised:
        await builder.avatars().confirm(user.id, key)

    assert raised.value.code is ErrorCode.UPLOAD_REJECTED
    assert object_storage.deleted == [key]


async def test__avatar__infected_object_is_rejected(
    builder: ServiceBuilder,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    object_storage: InMemoryObjectStorage,
) -> None:
    user = await create_user(db_session, hasher)
    key = await _uploaded(builder, object_storage, user, _PNG)
    object_storage.infected.add(key)

    with raises(DomainError) as raised:
        await builder.avatars().confirm(user.id, key)

    assert raised.value.code is ErrorCode.UPLOAD_REJECTED


@mark.parametrize(
    "template",
    [
        "avatars/{other}/0123456789abcdef0123456789abcdef.png",
        "avatars/{own}/../{other}/0123456789abcdef0123456789abcdef.png",
        "avatars/{own}/0123456789abcdef0123456789abcdef.png",  # never uploaded
        "0123456789abcdef0123456789abcdef.png",  # no user prefix, object exists
    ],
)
async def test__avatar__foreign_malformed_or_missing_key_is_not_found(
    template: str,
    builder: ServiceBuilder,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    object_storage: InMemoryObjectStorage,
) -> None:
    user = await create_user(db_session, hasher)
    other = await create_user(db_session, hasher, email="other@example.com")
    object_storage.put(template.format(own=other.id, other=other.id), _PNG)

    with raises(DomainError) as raised:
        await builder.avatars().confirm(user.id, template.format(own=user.id, other=other.id))

    assert raised.value.code is ErrorCode.NOT_FOUND
    assert object_storage.deleted == []


async def test__avatar__inactive_account_cannot_confirm(
    builder: ServiceBuilder,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    object_storage: InMemoryObjectStorage,
) -> None:
    user = await create_user(db_session, hasher, status=UserStatus.INACTIVE)
    key = await _uploaded(builder, object_storage, user, _PNG)

    with raises(DomainError) as raised:
        await builder.avatars().confirm(user.id, key)

    assert raised.value.code is ErrorCode.UNAUTHENTICATED


async def test__avatar__failed_delete_of_previous_object_does_not_fail_confirm(
    builder: ServiceBuilder,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    object_storage: InMemoryObjectStorage,
    mocker: MockerFixture,
) -> None:
    user = await create_user(db_session, hasher)
    first = await _uploaded(builder, object_storage, user, _PNG)
    await builder.avatars().confirm(user.id, first)
    second = await _uploaded(builder, object_storage, user, _PNG)
    mocker.patch.object(object_storage, "delete", side_effect=ObjectStorageError)

    profile = await builder.avatars().confirm(user.id, second)

    assert profile.avatar_key == second


@mark.parametrize(
    argnames="has_previous",
    argvalues=(param(False, id="first_avatar"), param(True, id="replacement")),
)
async def test__avatar__stale_overlapping_confirm_is_refused(
    has_previous: bool,
    builder: ServiceBuilder,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    object_storage: InMemoryObjectStorage,
    mocker: MockerFixture,
) -> None:
    user = await create_user(db_session, hasher)
    user_id = user.id  # the rollback of the refused confirm expires `user`
    if has_previous:
        previous = await _uploaded(builder, object_storage, user, _PNG)
        await builder.avatars().confirm(user.id, previous)
    stale = await _uploaded(builder, object_storage, user, _PNG)
    newer = await _uploaded(builder, object_storage, user, _PNG)
    is_overtaken = False

    async def overtake(key: str) -> bool:
        """While the first scan of `stale` runs, both keys get confirmed."""
        nonlocal is_overtaken
        if not is_overtaken:
            is_overtaken = True
            await builder.avatars().confirm(user.id, stale)
            await builder.avatars().confirm(user.id, newer)
        return True

    mocker.patch.object(object_storage, "scan", side_effect=overtake)

    with raises(DomainError) as raised:
        await builder.avatars().confirm(user.id, stale)

    _, profile = await builder.profile().get_me(user_id)
    assert raised.value.code is ErrorCode.INVALID_STATE_TRANSITION
    assert profile.avatar_key == newer
    assert newer in object_storage.objects


async def test__avatar__overlapping_confirm_of_the_same_key_succeeds(
    builder: ServiceBuilder,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    object_storage: InMemoryObjectStorage,
    mocker: MockerFixture,
) -> None:
    user = await create_user(db_session, hasher)
    key = await _uploaded(builder, object_storage, user, _PNG)
    is_overtaken = False

    async def overtake(scanned_key: str) -> bool:
        nonlocal is_overtaken
        if not is_overtaken:
            is_overtaken = True
            await builder.avatars().confirm(user.id, key)
        return True

    mocker.patch.object(object_storage, "scan", side_effect=overtake)

    profile = await builder.avatars().confirm(user.id, key)

    assert profile.avatar_key == key
    assert object_storage.deleted == []


@mark.parametrize(argnames="method", argvalues=("presign_upload", "describe", "scan"))
@mark.parametrize(
    argnames="is_hanging",
    argvalues=(param(False, id="store_error"), param(True, id="time_limit")),
)
async def test__avatar__storage_failure_is_not_available(
    is_hanging: bool,
    method: str,
    builder: ServiceBuilder,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    object_storage: InMemoryObjectStorage,
    mocker: MockerFixture,
) -> None:
    user = await create_user(db_session, hasher)
    key = await _uploaded(builder, object_storage, user, _PNG)
    mocker.patch(_TIMEOUT_CONSTANT, 0.01)
    failure = _hang if is_hanging else ObjectStorageError
    mocker.patch.object(object_storage, method, side_effect=failure)

    with raises(DomainError) as raised:
        if method == "presign_upload":
            await builder.avatars().upload_url(user.id, "image/png", 100)
        else:
            await builder.avatars().confirm(user.id, key)

    assert raised.value.code is ErrorCode.NOT_AVAILABLE
    assert object_storage.deleted == []


async def test__avatar__hanging_delete_is_cut_off_by_the_time_limit(
    builder: ServiceBuilder,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    object_storage: InMemoryObjectStorage,
    mocker: MockerFixture,
) -> None:
    user = await create_user(db_session, hasher)
    first = await _uploaded(builder, object_storage, user, _PNG)
    await builder.avatars().confirm(user.id, first)
    second = await _uploaded(builder, object_storage, user, _PNG)
    mocker.patch(_TIMEOUT_CONSTANT, 0.05)
    cancelled: list[str] = []

    async def never_returns(key: str) -> None:
        try:
            await Event().wait()
        except CancelledError:
            cancelled.append(key)
            raise

    mocker.patch.object(object_storage, "delete", side_effect=never_returns)

    # The outer limit only stops the suite from hanging if the service has none.
    profile = await wait_for(builder.avatars().confirm(user.id, second), _GUARD_SECONDS)

    assert cancelled == [first]
    assert profile.avatar_key == second


async def test__avatar__retry_of_a_confirmed_key_does_not_touch_storage(
    builder: ServiceBuilder,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    object_storage: InMemoryObjectStorage,
    mocker: MockerFixture,
) -> None:
    user = await create_user(db_session, hasher)
    key = await _uploaded(builder, object_storage, user, _PNG)
    await builder.avatars().confirm(user.id, key)
    describe = mocker.patch.object(object_storage, "describe", side_effect=ObjectStorageError)
    scan = mocker.patch.object(object_storage, "scan", side_effect=ObjectStorageError)

    profile = await builder.avatars().confirm(user.id, key)

    assert profile.avatar_key == key
    describe.assert_not_awaited()
    scan.assert_not_awaited()
    assert object_storage.deleted == []


async def test__avatar__concurrent_confirms_in_two_sessions_keep_the_winner(
    migrated_engine: AsyncEngine,
    clean_committed_data: None,
    hasher: PasswordHasher,
    service_deps: ServiceDeps,
    job_queue: InMemoryJobQueue,
    object_storage: InMemoryObjectStorage,
    mocker: MockerFixture,
) -> None:
    async with (
        AsyncSession(migrated_engine, expire_on_commit=False) as first_session,
        AsyncSession(migrated_engine, expire_on_commit=False) as second_session,
    ):
        user_id = (await create_user(first_session, hasher)).id
        first_builder, second_builder = (
            ServiceBuilder(session=session, queue=job_queue, deps=service_deps)
            for session in (first_session, second_session)
        )
        upload = await first_builder.avatars().upload_url(user_id, "image/png", 100)
        previous = upload.object_key
        object_storage.put(previous, _PNG)
        await first_builder.avatars().confirm(user_id, previous)
        keys: list[str] = []
        for _ in range(2):
            upload = await first_builder.avatars().upload_url(user_id, "image/png", 100)
            object_storage.put(upload.object_key, _PNG)
            keys.append(upload.object_key)
        both_checked = Barrier(2)

        async def scan_together(key: str) -> bool:
            """Both requests have read the old avatar before either one saves."""
            await both_checked.wait()
            return True

        mocker.patch.object(object_storage, "scan", side_effect=scan_together)

        outcomes = await wait_for(
            gather(
                first_builder.avatars().confirm(user_id, keys[0]),
                second_builder.avatars().confirm(user_id, keys[1]),
                return_exceptions=True,
            ),
            _GUARD_SECONDS,
        )

    async with AsyncSession(migrated_engine) as reader, reader.begin():
        saved = await UserRepository(reader).get_profile(user_id)
        assert saved is not None
        live_key = saved.avatar_key

    refused = [outcome for outcome in outcomes if isinstance(outcome, DomainError)]
    assert [error.code for error in refused] == [ErrorCode.INVALID_STATE_TRANSITION]
    assert live_key == next(
        key for key, outcome in zip(keys, outcomes, strict=True) if outcome not in refused
    )
    assert live_key in object_storage.objects
    assert object_storage.deleted == [previous]


async def _uploaded(
    builder: ServiceBuilder,
    storage: InMemoryObjectStorage,
    user: User,
    data: bytes,
    *,
    content_type: str = "image/png",
) -> str:
    user_id: UUID = user.id
    upload = await builder.avatars().upload_url(user_id, content_type, 100)
    storage.put(upload.object_key, data)
    return upload.object_key


async def _hang(*args: str, **kwargs: str | int | timedelta) -> None:
    await sleep(1)  # far beyond the patched time limit
