"""A --jobs dry run: independent cases run in several processes, and its report matches the sequential one."""

from __future__ import annotations

import json
import xml.etree.ElementTree as ET  # nosec B405

import pytest
from pathlib import Path

from optics_framework.common.runner.event_stream import OutputMode
from optics_framework.helper.execute import RunnerArgs, dry_run_project

CONFIG = """\
driver_sources:
  - playwright:
      enabled: true
      capabilities: {browser: chromium, headless: true}
elements_sources:
  - playwright_find_element: {enabled: true}
"""


def _project(root: Path, modules: dict[str, list[tuple[str, ...]]], cases: dict[str, list[str]]) -> str:
    for folder in ("modules", "test_cases", "test_data"):
        (root / folder).mkdir(parents=True, exist_ok=True)
    (root / "config.yaml").write_text(CONFIG, encoding="utf-8")
    width = max(len(step) for steps in modules.values() for step in steps) - 1
    rows = [",".join(["module_name", "module_step"] + [f"param_{i}" for i in range(1, width + 1)])]
    for name, steps in modules.items():
        for step in steps:
            rows.append(",".join([name, *step, *[""] * (width - len(step) + 1)]))
    (root / "modules" / "modules.csv").write_text("\n".join(rows) + "\n", encoding="utf-8")
    (root / "test_cases" / "test_cases.csv").write_text(
        "test_case,test_step\n" + "".join(f"{case},{module}\n" for case, mods in cases.items() for module in mods),
        encoding="utf-8")
    (root / "test_data" / "elements.csv").write_text(
        "Element_Name,Element_ID\nelement_0,css=#a\nelement_1,css=#b\n", encoding="utf-8")
    return str(root)


def _shape(path: Path) -> list:
    root = ET.parse(path).getroot()  # nosec B314
    return [
        (suite.get("name"), suite.get("tests"), suite.get("failures"), suite.get("errors"))
        for suite in root.iter("testsuite")
    ] + [
        (case.get("name"), case.get("status"), tuple((kw.get("name"), kw.get("status")) for kw in case.iter("kw")))
        for case in root.iter("testcase")
    ]


def _run(project: str, jobs: int = 1) -> bool:
    return dry_run_project(RunnerArgs(folder_path=project, use_printer=False, output=OutputMode.NONE, jobs=jobs))


def test_a_jobs_report_matches_the_sequential_one(tmp_path):
    project = _project(
        tmp_path,
        {**{f"Module {m}": [("Press Element", "element_0"), ("Press Element", "element_1")] for m in range(4)},
         "Open": [("Press Element", "element_0")], "Close": [("Press Element", "element_1")]},
        {"Suite Setup": ["Open"], **{f"Case {c}": [f"Module {c}"] for c in range(4)}, "Suite Teardown": ["Close"]},
    )
    assert _run(project) is True
    sequential = _shape(tmp_path / "execution_output" / "junit_output.xml")

    assert _run(project, jobs=2) is True

    assert _shape(tmp_path / "execution_output" / "junit_output.xml") == sequential


def test_a_suite_that_passes_a_value_between_cases_runs_in_order(tmp_path):
    project = _project(
        tmp_path,
        {"Store": [("Evaluate", "${total}", "1 + 1")], "Use": [("Assert Equality", "${total}", "2")]},
        {"First": ["Store"], "Second": ["Use"]},
    )

    # The second case reads what the first one stores, so jobs must fall back to one case at a time.
    assert _run(project, jobs=2) is True


def test_worker_json_logs_are_merged_into_the_configured_path(tmp_path):
    project = _project(
        tmp_path,
        {"Module A": [("Press Element", "element_0")], "Module B": [("Press Element", "element_1")],
         "Open": [("Press Element", "element_0")], "Close": [("Press Element", "element_1")]},
        {"Suite Setup": ["Open"], "Case A": ["Module A"], "Case B": ["Module B"], "Suite Teardown": ["Close"]},
    )
    log = tmp_path / "events.json"
    (tmp_path / "config.yaml").write_text(
        CONFIG + f"json_log: true\njson_path: {log.as_posix()}\n", encoding="utf-8")

    def entries() -> list:
        events = json.loads(log.read_text(encoding="utf-8"))
        return [(e.get("entity_type"), e.get("name"), e.get("status")) for e in events if e.get("entity_type") != "execution"]

    assert _run(project) is True
    sequential = entries()

    assert _run(project, jobs=2) is True

    # Each worker writes its own log, and the parent merges them in case order: no case is lost.
    assert entries() == sequential


def test_worker_file_logs_are_appended_to_the_runs_own_in_share_order(tmp_path):
    from types import SimpleNamespace

    from optics_framework.helper.execute import _merge_worker_logs

    runner = SimpleNamespace(config=SimpleNamespace(
        file_log=True, log_path=None, execution_output_path=str(tmp_path / "out")))
    dirs = []
    for index, text in enumerate(("first\n", "second\n")):
        folder = tmp_path / f"worker {index}"
        folder.mkdir()
        (folder / "internal_logs.log").write_text(text, encoding="utf-8")
        (folder / "execution_logs.log").write_text(text.upper(), encoding="utf-8")
        dirs.append(str(folder))

    _merge_worker_logs(runner, dirs)

    assert (tmp_path / "out" / "internal_logs.log").read_text(encoding="utf-8") == "first\nsecond\n"
    assert (tmp_path / "out" / "execution_logs.log").read_text(encoding="utf-8") == "FIRST\nSECOND\n"


@pytest.mark.parametrize("second", ["login", "Login?"], ids=["same name in another case", "wildcard"])
def test_ambiguous_case_names_run_in_order(tmp_path, monkeypatch, second):
    from optics_framework.helper import execute as execute_module

    project = _project(
        tmp_path,
        {"Module A": [("Press Element", "element_0")], "Module B": [("Press Element", "element_1")]},
        {"Login": ["Module A"], second: ["Module B"]},
    )

    def no_workers(*_args, **_kwargs):
        raise AssertionError("an include of one case could select another, so no workers may start")

    monkeypatch.setattr(execute_module.multiprocessing, "get_context", no_workers)
    assert _run(project, jobs=2) is True
