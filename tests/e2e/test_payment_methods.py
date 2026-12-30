from http import HTTPMethod, HTTPStatus
from uuid import uuid4

from httpx import AsyncClient
from pytest import mark, raises
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.errors import DomainError, ErrorCode
from src.core.security import PasswordHasher
from src.services.factory import ServiceBuilder, ServiceDeps
from tests.e2e.conftest import bearer, login
from tests.fakes.queue import InMemoryJobQueue
from tests.helpers import audit_rows, create_admin, create_player_profile, create_user

pytestmark = mark.integration

_METHODS = "/api/v1/me/payment-methods"
_BODY = {"provider_token": "pm_abcdefgh12345678"}


async def test__payment_methods__add_list_and_remove(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    headers = await _adult(client, db_session, hasher, "player@example.com")

    added = await client.post(_METHODS, json=_BODY, headers=headers)
    repeated = await client.post(_METHODS, json=_BODY, headers=headers)
    listed = await client.get(_METHODS, headers=headers)
    removed = await client.delete(f"{_METHODS}/{added.json()['id']}", headers=headers)
    emptied = await client.get(_METHODS, headers=headers)

    assert [added.status_code, repeated.status_code] == [HTTPStatus.CREATED, HTTPStatus.OK]
    assert repeated.json() == added.json()
    assert listed.json() == {"items": [added.json()], "next_cursor": None}
    assert removed.status_code == HTTPStatus.NO_CONTENT
    assert emptied.json()["items"] == []


async def test__payment_methods__another_users_method_is_404(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    owner = await _adult(client, db_session, hasher, "owner@example.com")
    other = await _adult(client, db_session, hasher, "other@example.com")
    method_id = (await client.post(_METHODS, json=_BODY, headers=owner)).json()["id"]

    response = await client.delete(f"{_METHODS}/{method_id}", headers=other)
    listed = await client.get(_METHODS, headers=owner)

    assert response.status_code == HTTPStatus.NOT_FOUND
    assert [item["id"] for item in listed.json()["items"]] == [method_id]


async def test__payment_methods__a_card_number_is_refused_and_not_echoed(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    headers = await _adult(client, db_session, hasher, "player@example.com")
    pan = "4111111111111111"

    response = await client.post(_METHODS, json={"provider_token": pan}, headers=headers)

    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY
    assert pan not in response.text


@mark.parametrize(
    ("method", "path", "body"),
    [
        (HTTPMethod.GET, "", None),
        (HTTPMethod.POST, "", _BODY),
        (HTTPMethod.DELETE, f"/{uuid4()}", None),
    ],
    ids=["list", "add", "remove"],
)
async def test__payment_methods__child_login_is_forbidden(
    method: HTTPMethod,
    path: str,
    body: dict[str, str] | None,
    client: AsyncClient,
    db_session: AsyncSession,
    hasher: PasswordHasher,
) -> None:
    parent = await create_user(db_session, hasher, email="parent@example.com")
    child = await create_user(db_session, hasher, email="child@example.com")
    await create_player_profile(db_session, parent, is_dependent=True, login_user=child)
    headers = bearer((await login(client, "child@example.com"))["access_token"])

    response = await client.request(method, f"{_METHODS}{path}", json=body, headers=headers)

    assert (response.status_code, response.json()["error_code"]) == (
        HTTPStatus.FORBIDDEN,
        "CHILD_FORBIDDEN",
    )


async def test__payment_methods__changes_are_audited_once(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    headers = await _adult(client, db_session, hasher, "player@example.com")

    method_id = (await client.post(_METHODS, json=_BODY, headers=headers)).json()["id"]
    await client.post(_METHODS, json=_BODY, headers=headers)
    await client.delete(f"{_METHODS}/{method_id}", headers=headers)
    added = await audit_rows(db_session, "payment_method.added")
    removed = await audit_rows(db_session, "payment_method.removed")

    assert [str(row.target_id) for row in added] == [method_id]
    assert [str(row.target_id) for row in removed] == [method_id]


async def test__payment_methods__impersonator_cannot_add_and_removal_records_the_admin(
    client: AsyncClient, db_session: AsyncSession, hasher: PasswordHasher
) -> None:
    target = await create_user(db_session, hasher, email="player@example.com")
    target_id = target.id
    owner = bearer((await login(client, "player@example.com"))["access_token"])
    method_id = (await client.post(_METHODS, json=_BODY, headers=owner)).json()["id"]
    admin = await create_admin(db_session, hasher)
    admin_id = admin.id
    admin_headers = bearer((await login(client, admin.email))["access_token"])
    started = await client.post(
        f"/api/v1/admin/users/{target_id}/impersonate",
        json={"reason": "support ticket 4711"},
        headers=admin_headers,
    )
    acting = bearer(started.json()["access_token"])

    added = await client.post(_METHODS, json=_BODY, headers=acting)
    removed = await client.delete(f"{_METHODS}/{method_id}", headers=acting)
    rows = await audit_rows(db_session, "payment_method.removed")

    assert (added.status_code, added.json()["error_code"]) == (
        HTTPStatus.FORBIDDEN,
        "IMPERSONATION_FORBIDDEN",
    )
    assert removed.status_code == HTTPStatus.NO_CONTENT
    assert [str(row.act_user_id) for row in rows] == [str(admin_id)]


@mark.parametrize("method", [HTTPMethod.POST, HTTPMethod.DELETE])
async def test__payment_methods__service_refuses_a_missing_account(
    method: HTTPMethod, db_session: AsyncSession, service_deps: ServiceDeps
) -> None:
    """The route guards answer first over HTTP; this covers an account lost after them."""
    service = ServiceBuilder(
        session=db_session, queue=InMemoryJobQueue(), deps=service_deps
    ).payment_methods()

    with raises(DomainError) as refused:
        if method is HTTPMethod.POST:
            await service.add(uuid4(), _BODY["provider_token"])
        else:
            await service.remove(uuid4(), uuid4())

    assert refused.value.code is ErrorCode.NOT_FOUND


async def _adult(
    client: AsyncClient, session: AsyncSession, hasher: PasswordHasher, email: str
) -> dict[str, str]:
    await create_user(session, hasher, email=email)
    return bearer((await login(client, email))["access_token"])
