import sys
from importlib import import_module
from pathlib import Path
from re import findall

from pytest_mock import MockerFixture

from src.core.config import Settings
from src.core.ports import JobName

_SOURCE_ROOT = Path(__file__).parents[2] / "src"


def test__worker_settings__registers_a_function_for_every_job_the_code_enqueues(
    settings: Settings, mocker: MockerFixture
) -> None:
    # The module reads settings at import time; the test must not depend on the environment.
    mocker.patch("src.core.config.get_settings", return_value=settings)
    mocker.patch.dict(sys.modules)
    sys.modules.pop("src.jobs.worker", None)

    worker = import_module("src.jobs.worker")

    registered = {function.__name__ for function in worker.WorkerSettings.functions}
    enqueued = _enqueued_jobs()
    assert JobName.SEND_WELCOME_EMAIL in enqueued
    assert {job.value for job in enqueued} - registered == set()


def _enqueued_jobs() -> set[JobName]:
    """Every `JobName.X` referenced by application code outside the enum itself."""
    return {
        JobName[name]
        for path in _SOURCE_ROOT.rglob("*.py")
        for name in findall(r"JobName\.([A-Z_]+)", path.read_text(encoding="utf-8"))
    }
