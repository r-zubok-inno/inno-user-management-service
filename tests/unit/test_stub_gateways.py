from datetime import timedelta
from uuid import uuid4

from pytest import raises

from src.core.errors import DomainError, ErrorCode
from src.core.ports import ChargeState, PurchaseNotChargedError
from src.integrations.stub_gateways import (
    NoCommitmentsRsvpGateway,
    UnavailableCampSubmissionReader,
    UnavailablePurchaseGateway,
    UnconfiguredObjectStorage,
)


async def test__rsvp_stub__reports_no_commitments() -> None:
    gateway = NoCommitmentsRsvpGateway()

    commitments = await gateway.future_paid_commitment_ids(
        player_profile_id=uuid4(), trainer_ids=[uuid4()]
    )

    assert commitments == []


async def test__camp_stub__refuses_every_submission() -> None:
    reader = UnavailableCampSubmissionReader()

    with raises(DomainError) as raised:
        await reader.ensure_readable(uuid4())

    assert raised.value.code is ErrorCode.NOT_AVAILABLE


async def test__purchase_stub__refuses_to_complete_as_not_charged() -> None:
    gateway = UnavailablePurchaseGateway()

    with raises(PurchaseNotChargedError) as raised:
        await gateway.complete(
            approval_id=uuid4(),
            player_profile_id=uuid4(),
            trainer_id=uuid4(),
            subject_type="event",
            subject_id=uuid4(),
            amount_cents=100,
            token_amount=None,
        )

    assert raised.value.code is ErrorCode.NOT_AVAILABLE


async def test__purchase_stub__cancel_reports_nothing_charged() -> None:
    gateway = UnavailablePurchaseGateway()

    charge_state = await gateway.cancel(approval_id=uuid4())

    assert charge_state is ChargeState.NOT_CHARGED


async def test__unconfigured_storage__refuses_server_side_read_and_write() -> None:
    storage = UnconfiguredObjectStorage()

    with raises(DomainError) as read_refused:
        await storage.read(key="k", max_bytes=1)
    with raises(DomainError) as write_refused:
        await storage.write(key="k", data=b"x", content_type="image/png")

    assert read_refused.value.code is ErrorCode.NOT_AVAILABLE
    assert write_refused.value.code is ErrorCode.NOT_AVAILABLE


async def test__unconfigured_storage__fails_loudly_on_io_and_has_no_urls() -> None:
    storage = UnconfiguredObjectStorage()

    with raises(DomainError) as raised:
        await storage.presign_upload(
            key="k", content_type="image/png", size_bytes=1, expires_in=timedelta(minutes=1)
        )

    assert raised.value.code is ErrorCode.NOT_AVAILABLE
    assert storage.url_for("k") is None
