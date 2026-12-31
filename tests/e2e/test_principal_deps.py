from datetime import timedelta
from http import HTTPStatus
from typing import Annotated
from uuid import UUID, uuid4, uuid7

from fastapi import APIRouter, Depends, FastAPI
from httpx import ASGITransport, AsyncClient
from pytest import fixture, mark
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.deps import (
    Principal,
    SuperAdminScope,
    TenantScope,
    get_gated_principal,
    get_principal,
    require_role,
    require_super_admin_scope,
    require_tenant_scope,
)
from src.api.errors import register_exception_handlers
from src.api.state import AppState
from src.core.errors import ErrorCode
from src.core.security import AccessTokenCodec, PasswordHasher
from src.main import create_app
from src.models.enums import Role, UserStatus
from src.models.identity import ImpersonationSession, User
from src.services.factory import ServiceBuilder
from tests.e2e.conftest import bearer
from tests.fakes.clock import FrozenClock
from tests.helpers import create_admin, create_user, make_ctx

pytestmark = mark.integration


@fixture
async def probe(app_state: AppState) -> AsyncClient:
    """Minimal app with probe routes on top of the production error handlers."""
    app: FastAPI = create_app(app_state)
    router = APIRouter()

    @router.get("/probe/exempt")
    async def exempt(principal: Annotated[Principal, Depends(get_principal)]) -> dict[str, str]:
        return {"user": str(principal.user_id)}

    @router.get("/probe/gated")
    async def gated(
        principal: Annotated[Principal, Depends(get_gated_principal)],
    ) -> dict[str, str]:
        return {"role": principal.role.value}

    @router.get("/probe/trainer-only")
    async def trainer_only(
        principal: Annotated[Principal, Depends(require_role(Role.TRAINER))],
    ) -> dict[str, str]:
        return {"role": principal.role.value}

    @router.get("/probe/tenant")
    async def tenant(
        scope: Annotated[TenantScope, Depends(require_tenant_scope)],
    ) -> dict[str, str]:
        return {"trainer_id": str(scope.trainer_id)}

    @router.get("/probe/admin")
    async def admin(
        _: Annotated[SuperAdminScope, Depends(require_super_admin_scope)],
    ) -> dict[str, str]:
        return {"scope": "super_admin"}

    app.include_router(router)
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _token(
    codec: AccessTokenCodec, user_id: UUID, role: Role, trainer_id: UUID | None = None
) -> str:
    return codec.issue(user_id=user_id, role=role, trainer_id=trainer_id, family_id=uuid4())


async def test__principal__missing_or_garbage_token_is_401(probe: AsyncClient) -> None:
    missing = await probe.get("/probe/gated")
    garbage = await probe.get("/probe/gated", headers=bearer("not-a-jwt"))

    assert [missing.status_code, garbage.status_code] == [HTTPStatus.UNAUTHORIZED] * 2
    assert missing.json()["error_code"] == "UNAUTHENTICATED"


async def test__principal__valid_token_resolves_and_is_cached(
    probe: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    codec: AccessTokenCodec,
    redis: object,
) -> None:
    user = await create_user(db_session, hasher, role=Role.PLAYER)

    response = await probe.get(
        "/probe/gated", headers=bearer(await _token(codec, user.id, Role.PLAYER))
    )

    assert (response.status_code, response.json()) == (HTTPStatus.OK, {"role": "player"})
    assert await redis.exists(f"principal:{user.id}") == 1  # type: ignore[attr-defined]


async def test__principal__inactive_user_and_role_mismatch_are_401(
    probe: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, codec: AccessTokenCodec
) -> None:
    inactive = await create_user(
        db_session, hasher, email="i@example.com", status=UserStatus.INACTIVE
    )
    player = await create_user(db_session, hasher, email="p@example.com", role=Role.PLAYER)

    inactive_response = await probe.get(
        "/probe/gated", headers=bearer(await _token(codec, inactive.id, Role.PLAYER))
    )
    stale_role = await probe.get(
        "/probe/gated", headers=bearer(await _token(codec, player.id, Role.SUPER_ADMIN))
    )

    assert [inactive_response.status_code, stale_role.status_code] == [HTTPStatus.UNAUTHORIZED] * 2


async def test__principal__expired_token_is_401(
    probe: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    codec: AccessTokenCodec,
    clock: FrozenClock,
) -> None:
    user = await create_user(db_session, hasher)
    token = await _token(codec, user.id, Role.PLAYER)

    clock.advance(timedelta(minutes=15))

    assert (
        await probe.get("/probe/gated", headers=bearer(token))
    ).status_code == HTTPStatus.UNAUTHORIZED


async def test__principal__act_token_without_an_open_session_is_expired(
    probe: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, codec: AccessTokenCodec
) -> None:
    user = await create_user(db_session, hasher)
    token = codec.issue(
        user_id=user.id, role=Role.PLAYER, trainer_id=None, family_id=uuid4(), act=uuid4()
    )

    response = await probe.get("/probe/gated", headers=bearer(token))

    assert (response.status_code, response.json()["error_code"]) == (
        HTTPStatus.UNAUTHORIZED,
        ErrorCode.IMPERSONATION_EXPIRED,
    )


async def test__principal__act_token_with_open_session_carries_act(
    probe: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, builder: ServiceBuilder
) -> None:
    admin = await create_admin(db_session, hasher)
    target = await create_user(db_session, hasher, email="player@example.com")
    started = await builder.impersonation().start(
        admin_id=admin.id, target_id=target.id, reason="support ticket", ctx=make_ctx()
    )

    response = await probe.get("/probe/gated", headers=bearer(started.tokens.access_token))

    assert response.status_code == HTTPStatus.OK


async def test__principal__session_past_expires_at_is_expired_even_with_a_valid_jwt(
    probe: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    builder: ServiceBuilder,
    clock: FrozenClock,
) -> None:
    admin = await create_admin(db_session, hasher)
    target = await create_user(db_session, hasher, email="player@example.com")
    started = await builder.impersonation().start(
        admin_id=admin.id, target_id=target.id, reason="support ticket", ctx=make_ctx()
    )
    async with db_session.begin():
        await db_session.execute(
            update(ImpersonationSession).values(expires_at=clock.now() - timedelta(seconds=1))
        )

    response = await probe.get("/probe/gated", headers=bearer(started.tokens.access_token))

    assert response.json()["error_code"] == ErrorCode.IMPERSONATION_EXPIRED


async def test__principal__target_deactivated_mid_session_is_unauthenticated(
    probe: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, builder: ServiceBuilder
) -> None:
    admin = await create_admin(db_session, hasher)
    target = await create_user(db_session, hasher, email="player@example.com")
    started = await builder.impersonation().start(
        admin_id=admin.id, target_id=target.id, reason="support ticket", ctx=make_ctx()
    )
    async with db_session.begin():
        await db_session.execute(
            update(User).values(status=UserStatus.INACTIVE).where(User.id == target.id)
        )

    response = await probe.get("/probe/gated", headers=bearer(started.tokens.access_token))

    assert response.json()["error_code"] == ErrorCode.UNAUTHENTICATED


async def test__require_admin__impersonated_principal_gets_impersonation_forbidden(
    probe: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, builder: ServiceBuilder
) -> None:
    admin = await create_admin(db_session, hasher)
    target = await create_user(db_session, hasher, email="player@example.com")
    started = await builder.impersonation().start(
        admin_id=admin.id, target_id=target.id, reason="support ticket", ctx=make_ctx()
    )

    response = await probe.get("/probe/admin", headers=bearer(started.tokens.access_token))

    assert (response.status_code, response.json()["error_code"]) == (
        HTTPStatus.FORBIDDEN,
        ErrorCode.IMPERSONATION_FORBIDDEN,
    )


async def test__require_admin__plain_player_gets_forbidden_and_admin_passes(
    probe: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, codec: AccessTokenCodec
) -> None:
    admin = await create_admin(db_session, hasher)
    player = await create_user(db_session, hasher, email="player@example.com")

    as_player = await probe.get(
        "/probe/admin",
        headers=bearer(
            codec.issue(user_id=player.id, role=Role.PLAYER, trainer_id=None, family_id=uuid4())
        ),
    )
    as_admin = await probe.get(
        "/probe/admin",
        headers=bearer(
            codec.issue(user_id=admin.id, role=Role.SUPER_ADMIN, trainer_id=None, family_id=uuid4())
        ),
    )

    assert (as_player.json()["error_code"], as_admin.status_code) == (
        ErrorCode.FORBIDDEN,
        HTTPStatus.OK,
    )


async def test__forced_password_change__blocks_gated_but_not_exempt_routes(
    probe: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, codec: AccessTokenCodec
) -> None:
    user = await create_user(db_session, hasher, must_change_password=True)
    headers = bearer(await _token(codec, user.id, Role.PLAYER))

    gated = await probe.get("/probe/gated", headers=headers)
    exempt = await probe.get("/probe/exempt", headers=headers)

    assert (gated.status_code, gated.json()["error_code"]) == (
        HTTPStatus.FORBIDDEN,
        "PASSWORD_CHANGE_REQUIRED",
    )
    assert exempt.status_code == HTTPStatus.OK


async def test__require_role__rejects_other_roles_with_403(
    probe: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, codec: AccessTokenCodec
) -> None:
    player = await create_user(db_session, hasher, role=Role.PLAYER)

    response = await probe.get(
        "/probe/trainer-only", headers=bearer(await _token(codec, player.id, Role.PLAYER))
    )

    assert (response.status_code, response.json()["error_code"]) == (
        HTTPStatus.FORBIDDEN,
        "FORBIDDEN",
    )


async def test__tenant_scope__trainer_resolves_and_player_without_context_gets_404(
    probe: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, codec: AccessTokenCodec
) -> None:
    trainer = await create_user(db_session, hasher, email="t@example.com", role=Role.TRAINER)
    player = await create_user(db_session, hasher, email="p@example.com", role=Role.PLAYER)

    ok = await probe.get(
        "/probe/tenant", headers=bearer(await _token(codec, trainer.id, Role.TRAINER, trainer.id))
    )
    denied = await probe.get(
        "/probe/tenant", headers=bearer(await _token(codec, player.id, Role.PLAYER))
    )
    foreign = await probe.get(
        "/probe/tenant", headers=bearer(await _token(codec, trainer.id, Role.TRAINER, uuid4()))
    )

    assert ok.json() == {"trainer_id": str(trainer.id)}
    assert [denied.status_code, foreign.status_code] == [HTTPStatus.NOT_FOUND] * 2
    assert denied.json()["error_code"] == "CONTEXT_NOT_LINKED"


async def test__super_admin_scope__only_super_admin(
    probe: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, codec: AccessTokenCodec
) -> None:
    admin = await create_user(db_session, hasher, email="a@example.com", role=Role.SUPER_ADMIN)
    trainer = await create_user(db_session, hasher, email="t@example.com", role=Role.TRAINER)

    allowed = await probe.get(
        "/probe/admin", headers=bearer(await _token(codec, admin.id, Role.SUPER_ADMIN))
    )
    denied = await probe.get(
        "/probe/admin", headers=bearer(await _token(codec, trainer.id, Role.TRAINER, trainer.id))
    )

    assert (allowed.status_code, denied.status_code) == (HTTPStatus.OK, HTTPStatus.FORBIDDEN)


async def test__principal__default_rate_limit_is_300_per_minute(
    probe: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, codec: AccessTokenCodec
) -> None:
    user = await create_user(db_session, hasher)
    headers = bearer(await _token(codec, user.id, Role.PLAYER))

    statuses = [(await probe.get("/probe/exempt", headers=headers)).status_code for _ in range(301)]

    assert statuses[:300] == [HTTPStatus.OK] * 300
    assert statuses[300] == HTTPStatus.TOO_MANY_REQUESTS


async def test__require_role__super_admin_is_not_a_player_bypass() -> None:
    app = FastAPI()
    register_exception_handlers(app)

    @app.get("/probe", dependencies=[Depends(require_role(Role.PLAYER))])
    async def probe_route() -> dict[str, str]:
        return {"ok": "true"}

    app.dependency_overrides[get_gated_principal] = lambda: Principal(
        user_id=uuid7(),
        role=Role.SUPER_ADMIN,
        trainer_id=None,
        family_id=uuid7(),
        act=None,
        must_change_password=False,
        email_verified=True,
        context_valid=True,
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        response = await http.get("/probe")

    assert response.status_code == HTTPStatus.FORBIDDEN
    assert response.json()["error_code"] == ErrorCode.FORBIDDEN


async def test__principal__status_change_is_seen_despite_a_warm_cache(
    probe: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, codec: AccessTokenCodec
) -> None:
    user = await create_user(db_session, hasher, role=Role.PLAYER)
    headers = bearer(await _token(codec, user.id, Role.PLAYER))
    warm = await probe.get("/probe/gated", headers=headers)
    async with db_session.begin():
        # Direct write: no cache invalidation happens.
        await db_session.execute(
            update(User).where(User.id == user.id).values(status=UserStatus.INACTIVE)
        )

    after = await probe.get("/probe/gated", headers=headers)

    assert (warm.status_code, after.status_code) == (HTTPStatus.OK, HTTPStatus.UNAUTHORIZED)
