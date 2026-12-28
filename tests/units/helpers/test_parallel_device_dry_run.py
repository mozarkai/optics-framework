"""`optics dry_run --on` checks each device independently, so --jobs can check several at once."""

from __future__ import annotations

import json
import shutil
import signal
import sys
import threading
import xml.etree.ElementTree as ET  # nosec B405
from pathlib import Path

import pytest

from optics_framework.common.runner.event_stream import OutputMode
from optics_framework.helper.device_pool import _dry_run_entry, _dry_run_stop_wait, dry_run_pool_main
from optics_framework.helper.execute import RunnerArgs

CONFIG = """\
elements_sources:
  - playwright_find_element:
      enabled: true
devices:
  first:
    driver_sources:
      - playwright:
          enabled: true
          capabilities: {browser: chromium, headless: true}
  second:
    driver_sources:
      - playwright:
          enabled: true
          capabilities: {browser: chromium, headless: true}
"""


def _project(root: Path) -> str:
    (root / "modules").mkdir(parents=True)
    (root / "test_cases").mkdir()
    (root / "test_data").mkdir()
    (root / "config.yaml").write_text(CONFIG, encoding="utf-8")
    (root / "modules" / "modules.csv").write_text(
        "module_name,module_step,param_1\nCheck,Press Element,element_0\n", encoding="utf-8")
    (root / "test_cases" / "test_cases.csv").write_text(
        "test_case,test_step\nCase A,Check\nCase B,Check\n", encoding="utf-8")
    (root / "test_data" / "elements.csv").write_text(
        "Element_Name,Element_ID\nelement_0,css=#a\n", encoding="utf-8")
    return str(root)


def _reports(folder: Path) -> dict:
    """Each entry's report without its timings: the suite, its cases and their keyword statuses."""
    reports = {}
    for path in sorted((folder / "execution_output").glob("*/junit_output.xml")):
        root = ET.parse(path).getroot()  # nosec B314
        reports[path.parent.name] = [
            (case.get("name"), case.get("status"), tuple((kw.get("name"), kw.get("status")) for kw in case.iter("kw")))
            for case in root.iter("testcase")
        ]
    return reports


def test_a_devices_dry_run_checks_each_device_with_the_same_report_in_parallel(tmp_path, monkeypatch):
    monkeypatch.setenv("OPTICS_NO_UPDATE_CHECK", "1")
    project = tmp_path / "project"
    folder = _project(project)

    dry_run_pool_main(folder, ["first", "second"], output=OutputMode.NONE)
    sequential = _reports(project)
    assert sorted(sequential) == ["first", "second"]

    shutil.rmtree(project / "execution_output")
    dry_run_pool_main(folder, ["first", "second"], output=OutputMode.NONE, jobs=2)

    assert _reports(project) == sequential


def test_parallel_dry_run_jsonl_lines_are_whole_and_named_by_entry(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("OPTICS_NO_UPDATE_CHECK", "1")
    project = tmp_path / "project"
    folder = _project(project)

    dry_run_pool_main(folder, ["first", "second"], output=OutputMode.JSONL, jobs=2)

    # The parent is the only process that writes stdout: every line is one whole JSON event,
    # attributed to the entry whose worker sent it.
    events = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.strip()]
    cases = {
        (event["name"], event["extra"]["device"])
        for event in events
        if event["entity_type"] == "test_case" and event["status"] == "PASS"
    }
    assert cases == {
        ("Case A", "first"), ("Case B", "first"), ("Case A", "second"), ("Case B", "second"),
    }
    assert sorted(_reports(project)) == ["first", "second"]


def test_a_worker_exits_without_publishing_when_the_parents_stop_pipe_closes(monkeypatch):
    # A parent killed outright cannot forward a stop: its closing pipe must end the worker
    # without publishing, or the orphan's partial report could later overwrite a retry's
    # report at the same entry path. (A forwarded user stop still stops gracefully.)
    import optics_framework.helper.device_pool as device_pool

    exited: list[int] = []

    def fake_exit(code):
        exited.append(code)
        raise SystemExit(code)

    monkeypatch.setattr(device_pool.os, "_exit", fake_exit)

    class _Closed:
        def recv(self):
            raise EOFError

    closed = _Closed()
    with pytest.raises(SystemExit):
        _dry_run_stop_wait(closed)

    assert exited == [128 + int(signal.SIGTERM)]


def test_a_worker_keeps_watching_for_parent_loss_after_forwarding_a_stop(monkeypatch):
    # A forwarded stop keeps its graceful report write only while the parent lives:
    # if the parent then dies during cleanup, the watcher must still exit unpublished.
    import optics_framework.helper.device_pool as device_pool

    exited: list[int] = []

    def fake_exit(code):
        exited.append(code)
        raise SystemExit(code)

    monkeypatch.setattr(device_pool.os, "_exit", fake_exit)
    received: list[int] = []
    delivered = signal.SIGINT if sys.platform == "win32" else signal.SIGTERM
    previous = signal.signal(delivered, lambda signum, _frame: received.append(signum))

    class _Link:
        def __init__(self):
            self.calls = 0

        def recv(self):
            self.calls += 1
            if self.calls == 1:
                return (int(signal.SIGTERM),)
            raise EOFError

    try:
        watcher = threading.Thread(target=_dry_run_stop_wait, args=(_Link(),), daemon=True)
        watcher.start()
        watcher.join(timeout=2)
        for _ in range(100):
            if exited:
                break
            threading.Event().wait(0.01)
    finally:
        signal.signal(delivered, previous)

    assert received == [int(delivered)]
    assert exited == [128 + int(signal.SIGTERM)]


def test_a_worker_forwards_a_startup_abort_without_rendering_it(tmp_path, monkeypatch, capsys):
    import optics_framework.helper.device_pool as device_pool
    from optics_framework.helper import execute as execute_module

    class _AbortingRunner:
        def __init__(self, args):
            execute_module.abort_with_panel(["no driver boom"], "E0104")

    class _Link:
        def __init__(self):
            self.sent = []

        def send(self, message):
            self.sent.append(message)

    class _BlockingStop:
        def recv(self):
            threading.Event().wait()

    monkeypatch.setattr(device_pool, "DryRunRunner", _AbortingRunner)
    link = _Link()
    args = RunnerArgs(folder_path=str(tmp_path), use_printer=False, output=OutputMode.NONE, device="first")

    _dry_run_entry(link, _BlockingStop(), args)

    assert link.sent == [("problem", ["no driver boom"], "E0104")]
    assert "Cannot start" not in capsys.readouterr().err
