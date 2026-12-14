from uuid import uuid4

from pytest import mark

from src.models.enums import Role
from src.models.identity import User
from src.services.tenancy import TenantContextService


def _user(role: Role) -> User:
    return User(id=uuid4(), email="u@example.com", password_hash="x", role=role)


async def test__tenancy__default_context_per_role() -> None:
    service = TenantContextService()
    trainer = _user(Role.TRAINER)

    assert await service.default_trainer_id(trainer) == trainer.id
    assert await service.default_trainer_id(_user(Role.SUPER_ADMIN)) is None
    assert await service.default_trainer_id(_user(Role.PLAYER)) is None  # links arrive in P2


@mark.parametrize(
    ("role", "own_id", "expected"),
    [(Role.TRAINER, True, True), (Role.TRAINER, False, False), (Role.SUPER_ADMIN, False, False)],
)
async def test__tenancy__trainer_valid_only_for_own_id(
    role: Role, own_id: bool, expected: bool
) -> None:
    service = TenantContextService()
    user = _user(role)

    assert await service.is_valid(user, user.id if own_id else uuid4()) is expected


async def test__tenancy__no_tenant_is_valid_for_admin_player_coach() -> None:
    service = TenantContextService()

    assert [
        await service.is_valid(_user(role), None)
        for role in (Role.SUPER_ADMIN, Role.PLAYER, Role.COACH)
    ] == [True] * 3
    assert await service.is_valid(_user(Role.TRAINER), None) is False


@mark.parametrize("role", [Role.SUPER_ADMIN, Role.PLAYER, Role.COACH])
async def test__tenancy__denies_any_tenant_claim_for_roles_without_links(role: Role) -> None:
    assert await TenantContextService().is_valid(_user(role), uuid4()) is False
