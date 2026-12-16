"""`optics dry_run --on` checks each device independently, so --jobs can check several at once."""

from __future__ import annotations

import json
import shutil
import signal
import sys
import threading
import xml.etree.ElementTree as ET  # nosec B405
from pathlib import Path

from optics_framework.common.runner.event_stream import OutputMode
from optics_framework.helper.device_pool import _dry_run_stop_wait, dry_run_pool_main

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


def test_a_worker_stops_itself_when_the_parents_stop_pipe_closes():
    # A parent killed outright cannot forward a stop: its closing pipe must end the worker
    # too, or the orphan would finish later and overwrite a retry's report at the same path.
    received: list[int] = []
    signum = signal.SIGINT if sys.platform == "win32" else signal.SIGTERM
    previous = signal.signal(signum, lambda _signum, _frame: received.append(_signum))

    class _Closed:
        def recv(self):
            raise EOFError

    try:
        watcher = threading.Thread(target=_dry_run_stop_wait, args=(_Closed(),), daemon=True)
        watcher.start()
        watcher.join(timeout=2)
        for _ in range(100):
            if received:
                break
            threading.Event().wait(0.01)
    finally:
        signal.signal(signum, previous)

    assert received == [int(signum)]
