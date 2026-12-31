"""S3 adapter against a local S3-compatible server."""

from datetime import timedelta
from http import HTTPStatus
from uuid import uuid4

from httpx import AsyncClient
from pytest import mark, raises

from src.core.ports import ObjectStorageError, PresignedUpload
from src.integrations.s3_storage import S3ObjectStorage, S3StorageConfig
from tests.fakes.clock import FrozenClock

pytestmark = mark.integration

_PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 100
_TTL = timedelta(minutes=5)


async def test__s3__presigned_upload_round_trip(s3_storage: S3ObjectStorage) -> None:
    key = f"avatars/{uuid4()}/a.png"

    upload = await _presign(s3_storage, key)
    async with AsyncClient() as http:
        response = await http.put(upload.url, content=_PNG, headers=dict(upload.headers))
    stored = await s3_storage.describe(key)

    assert response.status_code == HTTPStatus.OK, response.text
    assert stored is not None
    assert (stored.size_bytes, stored.head) == (len(_PNG), _PNG[:16])
    assert await s3_storage.read(key, max_bytes=8) == _PNG[:8]


async def test__s3__presigned_upload_cannot_overwrite(s3_storage: S3ObjectStorage) -> None:
    upload = await _presign(s3_storage, f"avatars/{uuid4()}/a.png")

    async with AsyncClient() as http:
        await http.put(upload.url, content=_PNG, headers=dict(upload.headers))
        again = await http.put(upload.url, content=_PNG, headers=dict(upload.headers))

    assert again.status_code == HTTPStatus.PRECONDITION_FAILED


async def test__s3__presigned_upload_rejects_another_size(s3_storage: S3ObjectStorage) -> None:
    upload = await _presign(s3_storage, f"avatars/{uuid4()}/a.png")
    headers = {k: v for k, v in upload.headers.items() if k != "Content-Length"}

    async with AsyncClient() as http:
        response = await http.put(upload.url, content=_PNG + b"x", headers=headers)

    assert response.status_code == HTTPStatus.FORBIDDEN


async def test__s3__missing_object_and_prefix_delete(s3_storage: S3ObjectStorage) -> None:
    prefix = f"logos/{uuid4()}/"
    await s3_storage.write(f"{prefix}a.png", _PNG, content_type="image/png")
    await s3_storage.write(f"{prefix}b.png", _PNG, content_type="image/png")

    await s3_storage.delete_prefix(prefix)
    await s3_storage.delete(f"{prefix}a.png")  # deleting a missing key is not an error

    assert await s3_storage.describe(f"{prefix}a.png") is None
    assert await s3_storage.read(f"{prefix}b.png", max_bytes=8) is None


async def test__s3__store_failure_is_an_object_storage_error(
    s3_endpoint: str, clock: FrozenClock
) -> None:
    storage = S3ObjectStorage(
        S3StorageConfig(
            bucket="no-such-bucket",
            region="us-east-1",
            endpoint_url=s3_endpoint,
            public_endpoint_url=None,
            public_base_url=s3_endpoint,
            access_key_id="test",
            secret_access_key="test",
        ),
        clock,
    )

    with raises(ObjectStorageError):
        await storage.write("logos/a.png", _PNG, content_type="image/png")


async def _presign(storage: S3ObjectStorage, key: str) -> PresignedUpload:
    return await storage.presign_upload(
        key=key, content_type="image/png", size_bytes=len(_PNG), expires_in=_TTL
    )
