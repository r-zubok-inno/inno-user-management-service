from pytest_mock import MockerFixture

from src.db.session import create_engine


def test__create_engine__bounds_the_connect_timeout(mocker: MockerFixture) -> None:
    factory = mocker.patch("src.db.session.create_async_engine")

    create_engine("postgresql+asyncpg://unused@localhost/unused")

    assert factory.call_args.kwargs["connect_args"] == {"timeout": 5}
