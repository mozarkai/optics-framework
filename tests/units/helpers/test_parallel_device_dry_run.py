"""`optics dry_run --on` checks each device independently, so --jobs can check several at once."""

from __future__ import annotations

import shutil
import xml.etree.ElementTree as ET  # nosec B405
from pathlib import Path

from optics_framework.common.runner.event_stream import OutputMode
from optics_framework.helper.device_pool import dry_run_pool_main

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
    """Each device's report without its timings: the suite, its cases and their keyword statuses."""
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
