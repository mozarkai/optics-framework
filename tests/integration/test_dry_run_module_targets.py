"""The dry-run CLI validates statically named flow-control modules without running them."""
import json
import subprocess  # nosec B404
import sys

import pytest

pytest.importorskip("playwright", reason="the project uses the playwright driver")

pytestmark = pytest.mark.black_box

CONFIG = """\
driver_sources:
  - playwright:
      enabled: true
      capabilities:
        headless: true
elements_sources:
  - playwright_find_element:
      enabled: true
"""


def write_project(tmp_path, steps):
    (tmp_path / "config.yaml").write_text(CONFIG, encoding="utf-8")
    (tmp_path / "test_cases.csv").write_text("test_case,test_step\nCheckout,Entry\n", encoding="utf-8")
    (tmp_path / "modules.csv").write_text(
        "module_name,module_step,param_1,param_2,param_3\n" + steps + "\n",
        encoding="utf-8",
    )

    (tmp_path / "elements.csv").write_text("element_name,element_id\nnext_module,Chosen At Runtime\n", encoding="utf-8")


@pytest.mark.parametrize("runner", ["test_runner", "pytest"])
@pytest.mark.parametrize(("steps", "reference"), [
    pytest.param("Entry,Execute Module,module_name=Missing", "Missing", id="execute-outside-definition"),
    pytest.param("Entry,Execute Module,Receipt-$${region}", "Receipt-${region}", id="escaped-missing"),
    pytest.param(
        "Entry,Execute Module,Receipt-$${region}\nReceipt-${region},Sleep,0",
        None,
        id="escaped-defined",
    ),
    pytest.param("Entry,Run Loop,Missing,2", "Missing", id="loop-body"),
    pytest.param(
        "Entry,Condition,1 == 1,Done,Missing\nDone,Sleep,0",
        "Missing",
        id="condition-else",
    ),
    pytest.param(
        "Entry,Execute Module,Outer\nOuter,Run Loop,Missing,2",
        "Outer -> Missing",
        id="nested-loop-body",
    ),
    pytest.param(
        "Entry,Execute Module,Outer\nOuter,Run Loop,Inner,2\nInner,Assert Equality,1,2",
        None,
        id="defined-modules-are-not-executed",
    ),
    pytest.param(
        "Entry,Execute Module,${next_module}",
        None,
        id="runtime-module-name",
    ),
    pytest.param(
        "Entry,Sleep,0\nUnused,Execute Module,Missing",
        None,
        id="unreachable-module",
    ),
])
def test_dry_run_validates_static_module_targets(tmp_path, cli, runner, steps, reference):
    write_project(tmp_path, steps)
    ran = cli("dry_run", str(tmp_path), "--runner", runner, "--output", "jsonl")
    keyword = steps.split(",", 2)[1]
    assert ran.returncode == (0 if reference is None else 1), (ran.stdout, ran.stderr)
    events = [json.loads(line) for line in ran.stdout.splitlines() if line.startswith("{")]
    terminal = [
        event for event in events
        if event["entity_type"] == "keyword" and event["name"] == keyword and event["status"] != "RUNNING"
    ]
    assert [event["status"] for event in terminal] == ["PASS" if reference is None else "FAIL"], events
    if reference is not None:
        assert terminal[0]["code"] == "E0601"
        assert f"(reference: {reference})" in terminal[0]["message"]


@pytest.mark.parametrize("runner", ["test_runner", "pytest"])
def test_cyclic_module_references_finish_dry_run(tmp_path, runner):
    write_project(tmp_path, "Entry,Execute Module,A\nA,Execute Module,B\nB,Execute Module,A")
    ran = subprocess.run(  # nosec B603
        [sys.executable, "-c", "from optics_framework.helper.cli import main; main()",
         "dry_run", str(tmp_path), "--runner", runner, "--output", "plain"],
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert ran.returncode == 0, (ran.stdout, ran.stderr)
