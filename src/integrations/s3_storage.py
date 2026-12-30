"""S3-compatible `ObjectStorage`. boto3 is blocking, so every call runs in a worker thread."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from functools import partial
from typing import cast

from anyio import to_thread
from boto3 import client as boto_client
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from structlog import get_logger

from src.core.config import Settings
from src.core.ports import (
    Clock,
    ObjectStorage,
    ObjectStorageError,
    PresignedUpload,
    StoredObject,
)
from src.integrations.stub_gateways import UnconfiguredObjectStorage

_HEAD_BYTES = 16
_URL_TTL_SECONDS = 600
_MISSING = frozenset({"404", "NoSuchKey", "NotFound"})
_logger = get_logger(__name__)


@dataclass(frozen=True)
class S3StorageConfig:
    bucket: str
    region: str
    endpoint_url: str | None
    public_endpoint_url: str | None  # host clients can reach, when it differs
    public_base_url: str  # published logos
    access_key_id: str | None
    secret_access_key: str | None


class S3ObjectStorage:
    def __init__(self, config: S3StorageConfig, clock: Clock) -> None:
        self._bucket = config.bucket
        self._public_base_url = config.public_base_url.rstrip("/")
        self._clock = clock
        options = Config(
            signature_version="s3v4",
            s3={"addressing_style": "path"},
            connect_timeout=3,
            read_timeout=5,
            retries={"max_attempts": 2, "mode": "standard"},
            # Default checksums would be signed into presigned URLs that clients cannot satisfy.
            request_checksum_calculation="when_required",
            response_checksum_validation="when_required",
        )
        make = partial(
            boto_client,
            "s3",
            region_name=config.region,
            aws_access_key_id=config.access_key_id,
            aws_secret_access_key=config.secret_access_key,
            config=options,
        )
        self._client = make(endpoint_url=config.endpoint_url)
        self._signer = make(endpoint_url=config.public_endpoint_url or config.endpoint_url)

    async def presign_upload(
        self, *, key: str, content_type: str, size_bytes: int, expires_in: timedelta
    ) -> PresignedUpload:
        # In a thread: signing may first refresh role credentials over the network.
        url = await _call(
            partial(
                self._signer.generate_presigned_url,
                "put_object",
                Params={
                    "Bucket": self._bucket,
                    "Key": key,
                    "ContentType": content_type,
                    "ContentLength": size_bytes,
                    "IfNoneMatch": "*",
                },
                ExpiresIn=int(expires_in.total_seconds()),
            )
        )
        headers = {
            "Content-Type": content_type,
            "Content-Length": str(size_bytes),
            "If-None-Match": "*",
        }
        return PresignedUpload(cast("str", url), headers, self._clock.now() + expires_in)

    async def describe(self, key: str) -> StoredObject | None:
        head = await _call(partial(self._client.head_object, Bucket=self._bucket, Key=key))
        if head is None:
            return None
        size = head["ContentLength"]
        first = await self.read(key, max_bytes=_HEAD_BYTES) if size else b""
        return None if first is None else StoredObject(size_bytes=size, head=first)

    async def scan(self, key: str) -> bool:
        """SEC-03 hook point: no scanner is chosen, so nothing is scanned."""
        return True

    async def read(self, key: str, *, max_bytes: int) -> bytes | None:
        def _download() -> bytes:
            body = self._client.get_object(Bucket=self._bucket, Key=key)["Body"]
            with body:
                return cast("bytes", body.read(max_bytes))

        return await _call(_download)

    async def write(self, key: str, data: bytes, *, content_type: str) -> None:
        # CSP cannot be object metadata; `attachment` stops an SVG running when opened directly.
        await _call(
            partial(
                self._client.put_object,
                Bucket=self._bucket,
                Key=key,
                Body=data,
                ContentType=content_type,
                ContentDisposition="attachment" if content_type == "image/svg+xml" else "inline",
            )
        )

    async def delete(self, key: str) -> None:
        await _call(partial(self._client.delete_object, Bucket=self._bucket, Key=key))

    async def delete_prefix(self, prefix: str) -> None:
        def _purge() -> None:
            pages = self._client.get_paginator("list_object_versions").paginate(
                Bucket=self._bucket, Prefix=prefix
            )
            for page in pages:
                found = [*page.get("Versions", []), *page.get("DeleteMarkers", [])]
                if not found:
                    continue
                result = self._client.delete_objects(
                    Bucket=self._bucket,
                    Delete={
                        "Objects": [
                            {"Key": item["Key"], "VersionId": item["VersionId"]} for item in found
                        ]
                    },
                )
                # A 200 can still carry per-key failures; erasure must not treat that as done.
                if result.get("Errors"):
                    raise ObjectStorageError("some objects were not deleted")

        await _call(_purge)

    def url_for(self, key: str) -> str | None:
        if not key.startswith("avatars/"):
            return f"{self._public_base_url}/{key}"
        try:
            url = self._signer.generate_presigned_url(
                "get_object",
                Params={"Bucket": self._bucket, "Key": key},
                ExpiresIn=_URL_TTL_SECONDS,
            )
        except (BotoCoreError, ClientError) as exc:
            # A missing download link must not fail the whole profile response.
            _logger.warning("storage.signing_failed", error_type=type(exc).__name__)
            return None
        return cast("str", url)


def build_object_storage(settings: Settings, clock: Clock) -> ObjectStorage:
    """Without a bucket every storage call is refused."""
    if settings.s3_bucket is None or settings.s3_public_base_url is None:
        return UnconfiguredObjectStorage()
    _logger.warning("storage.virus_scan_disabled")
    key_id, secret = settings.s3_access_key_id, settings.s3_secret_access_key
    return S3ObjectStorage(
        S3StorageConfig(
            bucket=settings.s3_bucket,
            region=settings.s3_region,
            endpoint_url=settings.s3_endpoint_url,
            public_endpoint_url=settings.s3_public_endpoint_url,
            public_base_url=settings.s3_public_base_url,
            access_key_id=key_id.get_secret_value() if key_id else None,
            secret_access_key=secret.get_secret_value() if secret else None,
        ),
        clock,
    )


async def _call[T](operation: Callable[[], T]) -> T | None:
    """None for a missing object; every other store failure is `ObjectStorageError`."""
    try:
        return await to_thread.run_sync(operation)
    except ClientError as exc:
        code = exc.response["Error"]["Code"]
        if code in _MISSING:
            return None
        raise ObjectStorageError(code) from exc
    except BotoCoreError as exc:
        raise ObjectStorageError(type(exc).__name__) from exc
