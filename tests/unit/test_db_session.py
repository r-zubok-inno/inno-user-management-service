from pytest_mock import MockerFixture

from src.db.session import create_engine


def test__create_engine__bounds_the_connect_timeout(mocker: MockerFixture) -> None:
    factory = mocker.patch("src.db.session.create_async_engine")
    mocker.patch("src.db.session.event")  # listeners cannot attach to a mocked engine

    create_engine("postgresql+asyncpg://unused@localhost/unused")

    assert factory.call_args.kwargs["connect_args"] == {"timeout": 5}


def test__create_engine__hides_sql_parameters_from_errors() -> None:
    engine = create_engine("postgresql+asyncpg://unused@localhost/unused")

    assert engine.sync_engine.hide_parameters is True
