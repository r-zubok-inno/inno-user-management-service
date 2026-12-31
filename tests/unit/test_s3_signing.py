"""Signing without any credentials. No network: every credential source is switched off."""

from datetime import timedelta

from pytest import MonkeyPatch, fixture, raises

from src.core.ports import ObjectStorageError
from src.integrations.s3_storage import S3ObjectStorage, S3StorageConfig
from tests.fakes.clock import FrozenClock

_CREDENTIAL_VARIABLES = (
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
    "AWS_PROFILE",
    "AWS_ROLE_ARN",
    "AWS_WEB_IDENTITY_TOKEN_FILE",
    "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI",
    "AWS_CONTAINER_CREDENTIALS_FULL_URI",
)


@fixture
def unsigned_storage(monkeypatch: MonkeyPatch, clock: FrozenClock) -> S3ObjectStorage:
    for name in _CREDENTIAL_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", "/dev/null")
    monkeypatch.setenv("AWS_CONFIG_FILE", "/dev/null")
    monkeypatch.setenv("BOTO_CONFIG", "/dev/null")
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    return S3ObjectStorage(
        S3StorageConfig(
            bucket="bucket",
            region="us-east-1",
            endpoint_url=None,
            public_endpoint_url=None,
            public_base_url="http://cdn.test",
            access_key_id=None,
            secret_access_key=None,
        ),
        clock,
    )


async def test__s3__upload_signing_failure_is_an_object_storage_error(
    unsigned_storage: S3ObjectStorage,
) -> None:
    with raises(ObjectStorageError):
        await unsigned_storage.presign_upload(
            key="avatars/a.png",
            content_type="image/png",
            size_bytes=1,
            expires_in=timedelta(minutes=5),
        )


def test__s3__download_signing_failure_gives_no_url(unsigned_storage: S3ObjectStorage) -> None:
    assert unsigned_storage.url_for("avatars/a.png") is None
