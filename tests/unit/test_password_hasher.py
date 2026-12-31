from pytest import fixture, mark, raises

from src.core.errors import DomainError, ErrorCode
from src.core.security import PasswordHasher
from tests.conftest import STRONG_PASSWORD


@fixture
def hasher() -> PasswordHasher:
    return PasswordHasher(time_cost=1, memory_cost_kib=8, parallelism=1, max_concurrency=2)


async def test__password_hasher__hash_then_verify(hasher: PasswordHasher) -> None:
    password_hash = await hasher.hash(STRONG_PASSWORD)

    assert password_hash.startswith("$argon2id$")
    assert await hasher.verify(password_hash, STRONG_PASSWORD) is True
    assert await hasher.verify(password_hash, "wrong-password-value") is False


async def test__password_hasher__verify_returns_false_for_malformed_hash(
    hasher: PasswordHasher,
) -> None:
    assert await hasher.verify("not-a-hash", STRONG_PASSWORD) is False


async def test__password_hasher__dummy_verify_runs_without_error(hasher: PasswordHasher) -> None:
    await hasher.dummy_verify(STRONG_PASSWORD)


@mark.parametrize("weak", ["short1!", "password1234", "aaaaaaaaaaaa"])
async def test__password_hasher__rejects_weak_passwords(hasher: PasswordHasher, weak: str) -> None:
    with raises(DomainError) as error:
        await hasher.validate_policy(weak)

    assert error.value.code is ErrorCode.WEAK_PASSWORD
    assert weak not in str(error.value.details)


async def test__password_hasher__accepts_strong_password(hasher: PasswordHasher) -> None:
    await hasher.validate_policy(STRONG_PASSWORD)


async def test__password_hasher__rejects_password_derived_from_user_input(
    hasher: PasswordHasher,
) -> None:
    with raises(DomainError):
        await hasher.validate_policy("player@example.com", user_inputs=["player@example.com"])
