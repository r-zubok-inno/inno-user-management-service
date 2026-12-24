from datetime import UTC, datetime
from uuid import uuid7

from pytest import mark

from src.models.enums import ApprovalStatus
from src.services.approvals import ApprovalView, from_payload, to_payload


@mark.parametrize(("amount_cents", "token_amount"), [(100, None), (None, 3)])
def test__approval_payload__round_trips_through_json_types(
    amount_cents: int | None, token_amount: int | None
) -> None:
    now = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)
    view = ApprovalView(
        id=uuid7(),
        player_profile_id=uuid7(),
        trainer_id=uuid7(),
        subject_type="event",
        subject_id=uuid7(),
        amount_cents=amount_cents,
        currency="USD" if amount_cents else None,
        token_amount=token_amount,
        status=ApprovalStatus.APPROVED,
        requested_at=now,
        expires_at=now,
        responded_at=None,
        parent_note=None,
    )

    assert from_payload(to_payload(view)) == view
