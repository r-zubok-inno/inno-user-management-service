from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from hmac import compare_digest
from hmac import new as hmac_new
from os import urandom
from secrets import token_urlsafe
from uuid import UUID, uuid4

from anyio import CapacityLimiter, to_thread
from argon2 import PasswordHasher as Argon2Hasher
from argon2.exceptions import InvalidHashError, VerificationError
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from jwt import PyJWTError, get_unverified_header
from jwt import decode as jwt_decode
from jwt import encode as jwt_encode
from zxcvbn import zxcvbn

from src.core.errors import DomainError, ErrorCode, ErrorDetailData
from src.core.ports import Clock
from src.models.enums import Role

_MIN_LENGTH = 12
_MAX_LENGTH = 128
_MIN_ZXCVBN_SCORE = 3
_ALGORITHM = "HS256"
_NONCE_BYTES = 12
_GRACE_INFO = b"refresh-grace-v1"
_ERASURE_EMAIL_INFO = b"erasure-email"
_DELIVERY_INFO = b"one-time-token-delivery-v1"


class PasswordHasher:
    """Argon2id with the NFR-005 cost parameters; CPU work runs in worker threads."""

    def __init__(
        self, *, time_cost: int, memory_cost_kib: int, parallelism: int, max_concurrency: int = 4
    ) -> None:
        self._hasher = Argon2Hasher(
            time_cost=time_cost, memory_cost=memory_cost_kib, parallelism=parallelism
        )
        self._limiter = CapacityLimiter(max_concurrency)
        # Verified against when the account does not exist, so the failure path costs the same.
        self._dummy_hash = self._hasher.hash(token_urlsafe(16))

    async def hash(self, password: str) -> str:
        return await to_thread.run_sync(self._hasher.hash, password, limiter=self._limiter)

    async def verify(self, password_hash: str, password: str) -> bool:
        try:
            return await to_thread.run_sync(
                self._hasher.verify, password_hash, password, limiter=self._limiter
            )
        except VerificationError, InvalidHashError:
            return False

    async def dummy_verify(self, password: str) -> None:
        await self.verify(self._dummy_hash, password)

    async def validate_policy(self, password: str, *, user_inputs: Sequence[str] = ()) -> None:
        if len(password) < _MIN_LENGTH:
            raise _weak("Password must be at least 12 characters.", "too_short")
        result = await to_thread.run_sync(
            lambda: zxcvbn(password, user_inputs=list(user_inputs), max_length=_MAX_LENGTH)
        )
        if result["score"] < _MIN_ZXCVBN_SCORE:
            warning = str(result["feedback"]["warning"]) or "Password is too easy to guess."
            raise _weak(warning, "low_score")


@dataclass(frozen=True)
class AccessClaims:
    user_id: UUID
    role: Role
    trainer_id: UUID | None
    family_id: UUID
    jti: str
    expires_at: datetime
    act: UUID | None = None


class ExpiredTokenError(DomainError):
    """Correctly signed but past `exp`. Carries the claims so callers can tell why."""

    def __init__(self, claims: AccessClaims) -> None:
        super().__init__(ErrorCode.UNAUTHENTICATED, "Authentication required.")
        self.claims = claims


class AccessTokenCodec:
    """HS256 access tokens. Claims: sub, role, trainer_id, fid, act?, jti, iat, exp (A1)."""

    def __init__(self, *, signing_key: str, kid: str, ttl: timedelta, clock: Clock) -> None:
        self._key = signing_key
        self._kid = kid
        self._ttl = ttl
        self._clock = clock

    @property
    def expires_in(self) -> int:
        return int(self._ttl.total_seconds())

    def ttl_seconds(self, cap: datetime | None = None) -> int:
        """Access TTL in seconds, shortened so the token never outlives `cap` (impersonation)."""
        if cap is None:
            return self.expires_in
        remaining = int((cap - self._clock.now()).total_seconds())
        return max(0, min(self.expires_in, remaining))

    def issue(
        self,
        *,
        user_id: UUID,
        role: Role,
        trainer_id: UUID | None,
        family_id: UUID,
        act: UUID | None = None,
        expires_at: datetime | None = None,
    ) -> str:
        now = self._clock.now()
        expires = now + self._ttl if expires_at is None else min(now + self._ttl, expires_at)
        payload: dict[str, str | int | None] = {
            "sub": str(user_id),
            "role": role.value,
            "trainer_id": str(trainer_id) if trainer_id else None,
            "fid": str(family_id),
            "jti": uuid4().hex,
            "iat": int(now.timestamp()),
            "exp": int(expires.timestamp()),
        }
        if act is not None:
            payload["act"] = str(act)
        return jwt_encode(payload, self._key, algorithm=_ALGORITHM, headers={"kid": self._kid})

    def decode(self, token: str) -> AccessClaims:
        # Expiry is checked against the injected Clock, not PyJWT's wall clock.
        try:
            header = get_unverified_header(token)
            if header.get("kid") != self._kid or header.get("alg") != _ALGORITHM:
                raise _unauthenticated()
            payload = jwt_decode(
                token,
                self._key,
                algorithms=[_ALGORITHM],
                options={
                    "verify_exp": False,
                    "verify_iat": False,
                    "require": ["sub", "exp", "jti", "fid", "role"],
                },
            )
            claims = AccessClaims(
                user_id=UUID(payload["sub"]),
                role=Role(payload["role"]),
                trainer_id=UUID(payload["trainer_id"]) if payload.get("trainer_id") else None,
                family_id=UUID(payload["fid"]),
                jti=str(payload["jti"]),
                expires_at=datetime.fromtimestamp(int(payload["exp"]), UTC),
                act=UUID(payload["act"]) if payload.get("act") else None,
            )
        except (PyJWTError, KeyError, ValueError, TypeError) as exc:
            raise _unauthenticated() from exc
        if claims.expires_at <= self._clock.now():
            raise ExpiredTokenError(claims)
        return claims


def generate_opaque_token() -> str:
    return token_urlsafe(32)  # 256 bits


def hash_token(token: str) -> str:
    return sha256(token.encode()).hexdigest()


def tokens_equal(left: str, right: str) -> bool:
    return compare_digest(left.encode(), right.encode())


def hmac_hash(value: str, salt: str) -> str:
    """Salted HMAC-SHA-256 for IP and user-agent values (BR-016)."""
    return hmac_new(salt.encode(), value.encode(), sha256).hexdigest()


def erasure_email_hash(email: str, salt: str) -> str:
    """HMAC of an erased email under a purpose-bound key (D-06)."""
    key = _derive_key(salt.encode(), _ERASURE_EMAIL_INFO)
    return hmac_new(key, email.lower().encode(), sha256).hexdigest()


def encrypt_grace(presented_token: str, successor_token: str) -> bytes:
    """AES-GCM under a key derived from the consumed token; the DB only stores the token's hash."""
    return _seal(_derive_key(presented_token.encode(), _GRACE_INFO), successor_token, None)


def decrypt_grace(presented_token: str, blob: bytes) -> str | None:
    return _open(_derive_key(presented_token.encode(), _GRACE_INFO), blob, None)


def encrypt_delivery(secret: str, token: str, *, row_id: UUID) -> bytes:
    """Seals a raw one-time token for the email job (decision A2); bound to its row id."""
    return _seal(_derive_key(secret.encode(), _DELIVERY_INFO), token, row_id.bytes)


def decrypt_delivery(secret: str, blob: bytes, *, row_id: UUID) -> str | None:
    return _open(_derive_key(secret.encode(), _DELIVERY_INFO), blob, row_id.bytes)


def _weak(message: str, code: str) -> DomainError:
    # Feedback strings come from zxcvbn and never contain the password itself.
    return DomainError(
        ErrorCode.WEAK_PASSWORD,
        "Password does not meet the policy.",
        details=[ErrorDetailData(field="new_password", message=message, code=code)],
    )


def _unauthenticated() -> DomainError:
    return DomainError(ErrorCode.UNAUTHENTICATED, "Authentication required.")


def _derive_key(material: bytes, info: bytes) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=info).derive(material)


def _seal(key: bytes, plaintext: str, associated_data: bytes | None) -> bytes:
    nonce = urandom(_NONCE_BYTES)
    return nonce + AESGCM(key).encrypt(nonce, plaintext.encode(), associated_data)


def _open(key: bytes, blob: bytes, associated_data: bytes | None) -> str | None:
    if len(blob) <= _NONCE_BYTES:
        return None
    try:
        plaintext = AESGCM(key).decrypt(blob[:_NONCE_BYTES], blob[_NONCE_BYTES:], associated_data)
    except InvalidTag:
        return None
    return plaintext.decode()
