from datetime import timedelta
from uuid import uuid4

from pytest import raises

from src.core.errors import DomainError, ErrorCode
from src.integrations.stub_gateways import NoCommitmentsRsvpGateway, UnconfiguredObjectStorage


async def test__rsvp_stub__reports_no_commitments() -> None:
    gateway = NoCommitmentsRsvpGateway()

    has_commitments = await gateway.has_future_paid_commitments(
        player_profile_id=uuid4(), trainer_ids=[uuid4()]
    )

    assert has_commitments is False


async def test__unconfigured_storage__fails_loudly_on_io_and_has_no_urls() -> None:
    storage = UnconfiguredObjectStorage()

    with raises(DomainError) as raised:
        await storage.presign_upload(
            key="k", content_type="image/png", size_bytes=1, expires_in=timedelta(minutes=1)
        )

    assert raised.value.code is ErrorCode.NOT_AVAILABLE
    assert storage.url_for("k") is None
