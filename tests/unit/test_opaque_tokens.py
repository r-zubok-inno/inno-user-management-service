from uuid import uuid4

from src.core.security import (
    decrypt_delivery,
    decrypt_grace,
    encrypt_delivery,
    encrypt_grace,
    generate_opaque_token,
    hash_token,
    hmac_hash,
    tokens_equal,
)


def test__opaque_token__is_long_unique_and_hashes_to_sha256_hex() -> None:
    first, second = generate_opaque_token(), generate_opaque_token()

    assert first != second
    assert len(first) >= 43
    assert len(hash_token(first)) == 64
    assert hash_token(first) == hash_token(first)


def test__tokens_equal__is_exact_match() -> None:
    assert tokens_equal(hash_token("a"), hash_token("a")) is True
    assert tokens_equal(hash_token("a"), hash_token("b")) is False


def test__hmac_hash__depends_on_salt_and_value() -> None:
    assert hmac_hash("203.0.113.7", "salt-one-123456") != hmac_hash(
        "203.0.113.7", "salt-two-123456"
    )
    assert hmac_hash("a", "salt-one-123456") != hmac_hash("b", "salt-one-123456")
    assert len(hmac_hash("a", "salt-one-123456")) == 64


def test__grace_crypto__round_trips_with_presented_token() -> None:
    presented, successor = generate_opaque_token(), generate_opaque_token()

    assert decrypt_grace(presented, encrypt_grace(presented, successor)) == successor


def test__grace_crypto__wrong_token_or_corrupt_blob_returns_none() -> None:
    blob = encrypt_grace("presented-token", "successor-token")

    assert decrypt_grace("another-token", blob) is None
    assert decrypt_grace("presented-token", blob[:-1] + bytes([blob[-1] ^ 1])) is None
    assert decrypt_grace("presented-token", b"short") is None


def test__delivery_crypto__round_trips_and_is_bound_to_row_and_key() -> None:
    row_id = uuid4()
    blob = encrypt_delivery("d" * 32, "raw-token", row_id=row_id)

    assert decrypt_delivery("d" * 32, blob, row_id=row_id) == "raw-token"
    assert decrypt_delivery("d" * 32, blob, row_id=uuid4()) is None
    assert decrypt_delivery("e" * 32, blob, row_id=row_id) is None
    assert b"raw-token" not in blob
