from datetime import timedelta
from uuid import uuid4, uuid7

from pytest import fixture, mark
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.security import PasswordHasher
from src.models.approvals import PurchaseApproval
from src.models.enums import OneTimeTokenPurpose, Role
from src.models.identity import OneTimeToken, RefreshToken
from src.repositories.approvals import ApprovalRepository
from src.repositories.idempotency import IdempotencyRepository
from src.repositories.one_time_tokens import OneTimeTokenRepository
from src.repositories.refresh_tokens import RefreshTokenRepository
from src.repositories.users import UserRepository
from tests.conftest import START
from tests.fakes.clock import FrozenClock
from tests.helpers import (
    create_approval,
    create_player_profile,
    create_trainer,
    create_user,
    read,
)

pytestmark = mark.integration


@fixture
def hasher() -> PasswordHasher:
    return PasswordHasher(time_cost=1, memory_cost_kib=8, parallelism=1)


async def test__user_repository__finds_by_email_case_insensitively_and_by_username(
    db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    user = await create_user(db_session, hasher, email="Kid@Example.com", username="kid_1")
    repo = UserRepository(db_session)

    by_email = await read(db_session, lambda s: repo.find_by_login("kid@example.COM"))
    by_username = await read(db_session, lambda s: repo.find_by_login("KID_1"))
    missing = await read(db_session, lambda s: repo.find_by_login("nobody@example.com"))

    assert by_email is not None and by_email.id == user.id
    assert by_username is not None and by_username.id == user.id
    assert missing is None


async def test__one_time_token__is_single_use_and_purpose_bound(
    db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    user = await create_user(db_session, hasher)
    repo = OneTimeTokenRepository(db_session)
    async with db_session.begin():
        repo.add(
            OneTimeToken(
                id=uuid7(),
                user_id=user.id,
                purpose=OneTimeTokenPurpose.PASSWORD_RESET,
                token_hash="h1",
                expires_at=START + timedelta(hours=1),
            )
        )

    async with db_session.begin():
        wrong_purpose = await repo.consume("h1", OneTimeTokenPurpose.EMAIL_VERIFY, START)
        first = await repo.consume("h1", OneTimeTokenPurpose.PASSWORD_RESET, START)
        second = await repo.consume("h1", OneTimeTokenPurpose.PASSWORD_RESET, START)

    assert wrong_purpose is None
    assert first is not None and first.used_at == START
    assert second is None


async def test__one_time_token__expired_token_is_not_consumable(
    db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    user = await create_user(db_session, hasher)
    repo = OneTimeTokenRepository(db_session)
    async with db_session.begin():
        repo.add(
            OneTimeToken(
                id=uuid7(),
                user_id=user.id,
                purpose=OneTimeTokenPurpose.EMAIL_VERIFY,
                token_hash="h2",
                expires_at=START + timedelta(hours=24),
            )
        )

    async with db_session.begin():
        expired = await repo.consume(
            "h2", OneTimeTokenPurpose.EMAIL_VERIFY, START + timedelta(hours=24)
        )

    assert expired is None


async def test__one_time_token__supersede_open_marks_previous_as_used(
    db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    user = await create_user(db_session, hasher)
    repo = OneTimeTokenRepository(db_session)
    async with db_session.begin():
        repo.add(
            OneTimeToken(
                id=uuid7(),
                user_id=user.id,
                purpose=OneTimeTokenPurpose.PASSWORD_RESET,
                token_hash="old",
                expires_at=START + timedelta(hours=1),
            )
        )

    async with db_session.begin():
        await repo.supersede_open(user.id, OneTimeTokenPurpose.PASSWORD_RESET, START)
        consumed = await repo.consume("old", OneTimeTokenPurpose.PASSWORD_RESET, START)

    assert consumed is None


async def test__refresh_repository__revokes_family_and_other_families(
    db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    user = await create_user(db_session, hasher, role=Role.PLAYER)
    repo = RefreshTokenRepository(db_session)
    keep_family, other_family = uuid4(), uuid4()
    async with db_session.begin():
        for index, family in enumerate((keep_family, other_family, other_family)):
            repo.add(
                RefreshToken(
                    id=uuid7(),
                    user_id=user.id,
                    family_id=family,
                    trainer_id=None,
                    token_hash=f"h{index}",
                    expires_at=START + timedelta(days=30),
                )
            )

    async with db_session.begin():
        await repo.revoke_user_families(user.id, START, except_family_id=keep_family)
    revoked = {
        row.token_hash: row.revoked_at
        for row in await read(db_session, lambda s: repo.list_for_user(user.id))
    }

    assert revoked == {"h0": None, "h1": START, "h2": START}


async def test__approval_repository__expire_due_flips_only_due_pending_rows(
    db_session: AsyncSession, hasher: PasswordHasher, clock: FrozenClock
) -> None:
    due, fresh = await _two_approvals(db_session, hasher, clock)

    async with db_session.begin():
        flipped = await ApprovalRepository(db_session).expire_due(due.expires_at, limit=10)

    assert flipped == [due.id]  # boundary: expires_at == now is expired; `fresh` stays


async def test__idempotency_repository__second_reserve_returns_the_first_row(
    db_session: AsyncSession, hasher: PasswordHasher, clock: FrozenClock
) -> None:
    user = await create_user(db_session, hasher, email="parent@example.com")
    async with db_session.begin():
        repository = IdempotencyRepository(db_session)
        first = await repository.reserve(user.id, "k1", "POST /a", "h1", now=clock.now())
        second = await repository.reserve(user.id, "k1", "POST /a", "h2", now=clock.now())

    assert first is None
    assert second is not None and second.request_hash == "h1"


async def _two_approvals(
    session: AsyncSession, hasher: PasswordHasher, clock: FrozenClock
) -> tuple[PurchaseApproval, PurchaseApproval]:
    """The second one is requested an hour after the first."""
    trainer = await create_trainer(session, hasher)
    parent = await create_user(session, hasher, email="parent@example.com")
    child = await create_player_profile(session, parent, is_dependent=True)
    due = await create_approval(session, trainer, child, requested_at=clock.now())
    fresh = await create_approval(
        session, trainer, child, requested_at=clock.now() + timedelta(hours=1)
    )
    return due, fresh
