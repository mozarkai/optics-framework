import builtins
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from optics_framework.common.runner.test_runnner import PytestRunner


def _make_runner(tmp_path: Path) -> PytestRunner:
    runner = PytestRunner.__new__(PytestRunner)
    runner.session = MagicMock()
    runner.session.session_id = "sess-1"
    runner.session.config.execution_output_path = str(tmp_path)
    runner.event_manager = MagicMock()
    node = MagicMock()
    node.name = "tc1"
    runner._iter_test_cases = lambda: [node]
    runner.test_cases = MagicMock()
    return runner


@pytest.mark.asyncio
async def test_run_all_cleans_up_temp_dir_when_pytest_main_raises(tmp_path):
    runner = _make_runner(tmp_path)
    created: list[Path] = []
    orig_mkdtemp = tempfile.mkdtemp

    def track_mkdtemp(*args, **kwargs):
        d = Path(orig_mkdtemp(*args, **kwargs, dir=str(tmp_path)))
        created.append(d)
        return str(d)

    with (
        patch("optics_framework.common.runner.test_runnner._plan_report"),
        patch("optics_framework.common.runner.test_runnner.tempfile.mkdtemp", side_effect=track_mkdtemp),
        patch("optics_framework.common.runner.test_runnner.pytest.main", side_effect=RuntimeError("pytest crashed")),
    ):
        with pytest.raises(RuntimeError, match="pytest crashed"):
            await runner.run_all()

    assert len(created) == 1
    assert not created[0].exists()


@pytest.mark.asyncio
async def test_run_all_cleans_up_temp_dir_when_generated_file_write_raises(tmp_path):
    runner = _make_runner(tmp_path)
    created: list[Path] = []
    orig_mkdtemp = tempfile.mkdtemp
    orig_open = builtins.open

    def track_mkdtemp(*args, **kwargs):
        d = Path(orig_mkdtemp(*args, **kwargs, dir=str(tmp_path)))
        created.append(d)
        return str(d)

    def fail_on_test_file(file, *args, **kwargs):
        if "test_generated_" in str(file):
            raise OSError("disk full")
        return orig_open(file, *args, **kwargs)

    with (
        patch("optics_framework.common.runner.test_runnner._plan_report"),
        patch("optics_framework.common.runner.test_runnner.tempfile.mkdtemp", side_effect=track_mkdtemp),
        patch("builtins.open", side_effect=fail_on_test_file),
    ):
        with pytest.raises(OSError, match="disk full"):
            await runner.run_all()

    assert len(created) == 1
    assert not created[0].exists()


@pytest.mark.asyncio
async def test_run_all_cleans_up_temp_dir_on_normal_execution(tmp_path):
    runner = _make_runner(tmp_path)
    created: list[Path] = []
    orig_mkdtemp = tempfile.mkdtemp

    def track_mkdtemp(*args, **kwargs):
        d = Path(orig_mkdtemp(*args, **kwargs, dir=str(tmp_path)))
        created.append(d)
        return str(d)

    with (
        patch("optics_framework.common.runner.test_runnner._plan_report"),
        patch("optics_framework.common.runner.test_runnner.tempfile.mkdtemp", side_effect=track_mkdtemp),
        patch("optics_framework.common.runner.test_runnner.pytest.main", return_value=0),
        patch("optics_framework.common.runner.test_runnner.queue_event_sync"),
    ):
        await runner.run_all()

    assert len(created) == 1
    assert not created[0].exists()
