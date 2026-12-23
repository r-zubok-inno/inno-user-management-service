from http import HTTPStatus
from uuid import uuid4

from httpx import AsyncClient
from pytest import mark
from pytest_mock import MockerFixture
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.errors import ErrorCode
from src.core.security import AccessTokenCodec, PasswordHasher
from src.models.audit import AuditLog
from src.models.enums import Role
from src.services.factory import ServiceBuilder
from tests.e2e.conftest import bearer
from tests.helpers import create_admin, create_user, make_ctx, read

pytestmark = mark.integration

_ME = "/api/v1/me"


async def _audit_rows(session: AsyncSession) -> list[AuditLog]:
    async def query(inner: AsyncSession) -> list[AuditLog]:
        statement = select(AuditLog).where(AuditLog.action == "impersonation.request")
        return list((await inner.execute(statement)).scalars())

    return await read(session, query)


async def test__impersonation_audit__request_is_audited_before_handler_and_header_is_set(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, builder: ServiceBuilder
) -> None:
    admin = await create_admin(db_session, hasher)
    target = await create_user(db_session, hasher, email="player@example.com")
    started = await builder.impersonation().start(
        admin_id=admin.id, target_id=target.id, reason="support ticket", ctx=make_ctx()
    )

    response = await client.get(_ME, headers=bearer(started.tokens.access_token))

    rows = await _audit_rows(db_session)
    assert response.status_code == HTTPStatus.OK
    assert response.headers["X-Impersonated-By"] == str(admin.id)
    assert response.json()["impersonated_by"] == str(admin.id)
    assert [(r.actor_user_id, r.act_user_id, r.target_id, r.metadata_) for r in rows] == [
        (target.id, admin.id, target.id, {"method": "GET", "path": _ME})
    ]


async def test__impersonation_audit__plain_token_is_not_audited_and_has_no_header(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher, codec: AccessTokenCodec
) -> None:
    user = await create_user(db_session, hasher)
    token = codec.issue(user_id=user.id, role=Role.PLAYER, trainer_id=None, family_id=uuid4())

    response = await client.get(_ME, headers=bearer(token))

    assert "X-Impersonated-By" not in response.headers
    assert await _audit_rows(db_session) == []


async def test__impersonation_audit__forged_token_is_not_audited(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    response = await client.get(_ME, headers=bearer("not-a-jwt"))

    assert response.status_code == HTTPStatus.UNAUTHORIZED
    assert await _audit_rows(db_session) == []


async def test__impersonation_audit__write_failure_returns_503_and_skips_handler(
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
    builder: ServiceBuilder,
    mocker: MockerFixture,
) -> None:
    admin = await create_admin(db_session, hasher)
    target = await create_user(db_session, hasher, email="player@example.com")
    started = await builder.impersonation().start(
        admin_id=admin.id, target_id=target.id, reason="support ticket", ctx=make_ctx()
    )
    mocker.patch("src.api.impersonation.AuditService.record", side_effect=SQLAlchemyError("down"))
    handler = mocker.patch("src.api.v1.me.routes.ProfileService.get_me", create=True)

    response = await client.get(_ME, headers=bearer(started.tokens.access_token))

    assert response.status_code == HTTPStatus.SERVICE_UNAVAILABLE
    assert response.json()["error_code"] == ErrorCode.AUDIT_UNAVAILABLE
    handler.assert_not_called()
