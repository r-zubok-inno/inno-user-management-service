"""Prefix delete against canned store answers. No network."""

from pytest import raises
from pytest_mock import MockerFixture

from src.core.ports import ObjectStorageError
from src.integrations.s3_storage import S3ObjectStorage, S3StorageConfig
from tests.fakes.clock import FrozenClock


async def test__s3__a_partly_failed_prefix_delete_is_an_error(
    mocker: MockerFixture, clock: FrozenClock
) -> None:
    client = mocker.patch("src.integrations.s3_storage.boto_client").return_value
    client.get_paginator.return_value.paginate.return_value = [
        {"Versions": [{"Key": "logos/a.png", "VersionId": "1"}]}
    ]
    client.delete_objects.return_value = {"Errors": [{"Key": "logos/a.png"}]}
    storage = S3ObjectStorage(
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

    with raises(ObjectStorageError):
        await storage.delete_prefix("logos/")
