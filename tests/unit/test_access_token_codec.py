from datetime import timedelta
from uuid import uuid4

from jwt import encode as jwt_encode
from pytest import fixture, raises

from src.core.errors import DomainError, ErrorCode
from src.core.security import AccessTokenCodec
from src.models.enums import Role
from tests.fakes.clock import FrozenClock

_KEY = "k" * 32


@fixture
def codec(clock: FrozenClock) -> AccessTokenCodec:
    return AccessTokenCodec(signing_key=_KEY, kid="k1", ttl=timedelta(minutes=15), clock=clock)


def test__codec__round_trips_claims(codec: AccessTokenCodec) -> None:
    user_id, trainer_id, family_id = uuid4(), uuid4(), uuid4()

    claims = codec.decode(
        codec.issue(user_id=user_id, role=Role.PLAYER, trainer_id=trainer_id, family_id=family_id)
    )

    assert (claims.user_id, claims.role, claims.trainer_id, claims.family_id, claims.act) == (
        user_id,
        Role.PLAYER,
        trainer_id,
        family_id,
        None,
    )
    assert claims.jti


def test__codec__super_admin_has_null_trainer(codec: AccessTokenCodec) -> None:
    token = codec.issue(user_id=uuid4(), role=Role.SUPER_ADMIN, trainer_id=None, family_id=uuid4())

    assert codec.decode(token).trainer_id is None


def test__codec__rejects_expired_token_at_boundary(
    codec: AccessTokenCodec, clock: FrozenClock
) -> None:
    token = codec.issue(user_id=uuid4(), role=Role.PLAYER, trainer_id=None, family_id=uuid4())

    clock.advance(timedelta(minutes=15) - timedelta(seconds=1))
    codec.decode(token)
    clock.advance(timedelta(seconds=1))
    with raises(DomainError) as error:
        codec.decode(token)

    assert error.value.code is ErrorCode.UNAUTHENTICATED


def test__codec__rejects_tampered_signature(codec: AccessTokenCodec) -> None:
    token = codec.issue(user_id=uuid4(), role=Role.PLAYER, trainer_id=None, family_id=uuid4())

    with raises(DomainError):
        codec.decode(token[:-2] + ("AA" if not token.endswith("AA") else "BB"))


def test__codec__rejects_alg_none_and_other_algorithms(codec: AccessTokenCodec) -> None:
    payload = {
        "sub": str(uuid4()),
        "role": "super_admin",
        "jti": "j",
        "fid": str(uuid4()),
        "iat": 1,
        "exp": 4102444800,
        "trainer_id": None,
    }

    for token in (
        jwt_encode(payload, "", algorithm="none", headers={"kid": "k1"}),
        jwt_encode(payload, _KEY, algorithm="HS512", headers={"kid": "k1"}),
    ):
        with raises(DomainError):
            codec.decode(token)


def test__codec__rejects_unknown_kid(codec: AccessTokenCodec) -> None:
    payload = {
        "sub": str(uuid4()),
        "role": "player",
        "jti": "j",
        "fid": str(uuid4()),
        "iat": 1,
        "exp": 4102444800,
        "trainer_id": None,
    }

    with raises(DomainError):
        codec.decode(jwt_encode(payload, _KEY, algorithm="HS256", headers={"kid": "other"}))


def test__codec__expiry_cap_shortens_the_token_and_ttl(
    codec: AccessTokenCodec, clock: FrozenClock
) -> None:
    cap = clock.now() + timedelta(minutes=5)

    claims = codec.decode(
        codec.issue(
            user_id=uuid4(), role=Role.PLAYER, trainer_id=None, family_id=uuid4(), expires_at=cap
        )
    )

    assert claims.expires_at == cap
    assert codec.ttl_seconds(cap) == 300


def test__codec__expiry_cap_never_extends_the_ttl(
    codec: AccessTokenCodec, clock: FrozenClock
) -> None:
    assert codec.ttl_seconds(clock.now() + timedelta(hours=2)) == codec.expires_in
