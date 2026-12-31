import sys
from dataclasses import replace
from importlib import import_module
from pathlib import Path
from re import findall
from types import ModuleType
from typing import Any

from arq.connections import ArqRedis
from arq.worker import Function, Worker
from fakeredis import FakeAsyncRedis
from pytest import mark
from pytest_mock import MockerFixture

from src.core.config import Settings
from src.core.ports import JobName

_SOURCE_ROOT = Path(__file__).parents[2] / "src"


def test__worker_settings__registers_a_function_for_every_job_the_code_enqueues(
    settings: Settings, mocker: MockerFixture
) -> None:
    worker = _import_worker(settings, mocker)

    registered = {
        function.name if isinstance(function, Function) else function.__name__
        for function in worker.WorkerSettings.functions
    }
    enqueued = _enqueued_jobs()
    assert JobName.SEND_WELCOME_EMAIL in enqueued
    assert {job.value for job in enqueued} - registered == set()


def test__worker_settings__keeps_only_the_blocked_link_notice_result_for_an_hour(
    settings: Settings, mocker: MockerFixture
) -> None:
    worker = _import_worker(settings, mocker)

    kept = {
        function.name: function.keep_result_s
        for function in worker.WorkerSettings.functions
        if isinstance(function, Function)
    }
    assert kept == {JobName.NOTIFY_PARENT_SHARE_LINK_BLOCKED.value: 3600}
    assert worker.WorkerSettings.keep_result == 0


@mark.parametrize("failure", [None, RuntimeError("boom")], ids=["succeeded", "failed"])
async def test__worker_settings__merges_a_repeated_blocked_link_notice_after_the_job_ran(
    settings: Settings, mocker: MockerFixture, failure: Exception | None
) -> None:
    worker = _import_worker(settings, mocker)
    registered = next(
        function for function in worker.WorkerSettings.functions if isinstance(function, Function)
    )
    # Startup logging only, and fakeredis has no INFO command.
    mocker.patch("arq.worker.log_redis_info")
    runs: list[str] = []

    async def record(ctx: dict[str, Any], *, share_link_id: str) -> None:
        runs.append(share_link_id)
        if failure is not None:
            raise failure

    pool = ArqRedis(connection_pool=FakeAsyncRedis().connection_pool)
    runner = Worker(
        functions=[replace(registered, coroutine=record)],
        redis_pool=pool,
        keep_result=worker.WorkerSettings.keep_result,
        burst=True,
        poll_delay=0.01,
        handle_signals=False,
    )
    await pool.enqueue_job(registered.name, share_link_id="a", _job_id="notice:a")
    await runner.main()

    repeated = await pool.enqueue_job(registered.name, share_link_id="a", _job_id="notice:a")
    other_link = await pool.enqueue_job(registered.name, share_link_id="b", _job_id="notice:b")

    assert runs == ["a"]
    assert repeated is None
    assert other_link is not None
    assert 0 < await pool.ttl("arq:result:notice:a") <= 3600
    await pool.aclose()


def _import_worker(settings: Settings, mocker: MockerFixture) -> ModuleType:
    # The module reads settings at import time; the test must not depend on the environment.
    mocker.patch("src.core.config.get_settings", return_value=settings)
    mocker.patch.dict(sys.modules)
    sys.modules.pop("src.jobs.worker", None)
    return import_module("src.jobs.worker")


def _enqueued_jobs() -> set[JobName]:
    """Every `JobName.X` referenced by application code outside the enum itself."""
    return {
        JobName[name]
        for path in _SOURCE_ROOT.rglob("*.py")
        for name in findall(r"JobName\.([A-Z_]+)", path.read_text(encoding="utf-8"))
    }
