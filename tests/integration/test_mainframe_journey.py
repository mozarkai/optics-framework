"""End-to-end sample template and CLI journey tests for Mainframe (TN3270)."""

from __future__ import annotations

import ast
from collections import Counter
import json
import os
from pathlib import Path
import subprocess  # nosec B404 - invokes local pytest in an isolated subprocess
import sys
from types import SimpleNamespace
import xml.etree.ElementTree as ET

import cv2
import pytest

from optics_framework.helper import doctor, execute, generate, initialize
from optics_framework.samples.mainframe.mock_mainframe import MockTn3270Server


def test_mainframe_sample_init_doctor_dryrun_execute_and_generate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    initialize.create_project(
        SimpleNamespace(name="bank-demo", path=str(tmp_path), force=False, template="mainframe", git_init=False),
        show_next_steps=False,
        pick_template=False,
    )
    project_dir = tmp_path / "bank-demo"
    assert (project_dir / "mock_mainframe.py").is_file()
    assert (project_dir / "test_data" / "error_definitions.csv").is_file()

    with MockTn3270Server(tn3270e=True, broadcast_on_logon=True) as server:
        monkeypatch.setenv("MAINFRAME_URL", server.url)

        diag = doctor.diagnose(str(project_dir))
        assert diag.failed is False
        sections = dict(diag.sections)
        assert any(c.status == "ok" and f"127.0.0.1:{server.port}" in c.detail for c in sections["Mainframe"])
        assert any(c.name == "config: project" and c.status == "ok" for c in sections["Project"])

        execute.dryrun_main(str(project_dir), use_printer=False)
        assert execute.run_project(str(project_dir), use_printer=False) is True

        out_dir = project_dir / "execution_output"
        junit = ET.parse(out_dir / "junit_output.xml").getroot()  # nosec B314
        suite = junit.find(".//testsuite")
        assert suite is not None
        assert suite.attrib["failures"] == "0"
        assert suite.attrib["errors"] == "0"
        case_names = {tc.attrib.get("name", "") for tc in suite.findall("testcase")}
        assert "Account Balance Inquiry" in case_names
        assert "Invalid Account Check" in case_names

        screenshots = list(out_dir.glob("*.jpg"))
        assert screenshots
        img = cv2.imread(str(screenshots[0]), cv2.IMREAD_GRAYSCALE)
        assert img is not None
        assert float(img.mean()) > 1.0

        for artifact in out_dir.iterdir():
            if artifact.is_file() and artifact.suffix.lower() in {".xml", ".log", ".json", ".txt"}:
                assert "SYS1" not in artifact.read_text(encoding="utf-8", errors="ignore")

        generate.generate_test_file(str(project_dir), framework="pytest", output_filename="bank_demo_test.py")
        gen_path = project_dir / "generated" / "Tests" / "bank_demo_test.py"
        gen_code = gen_path.read_text(encoding="utf-8")
        ast.parse(gen_code)
        assert "tn3270" in gen_code
        assert "Broadcast" in gen_code

        # Execute the generated pytest file against the live TN3270E server.
        env = {**os.environ, "MAINFRAME_URL": server.url}
        gen_run = subprocess.run(
            [sys.executable, "-m", "pytest", str(gen_path), "-q", "--no-cov"],
            cwd=str(project_dir),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )  # nosec B603 - invokes trusted local pytest executable
        assert gen_run.returncode == 0, gen_run.stdout + gen_run.stderr


def test_mainframe_sample_repeat_fingerprints_each_screen_and_names_the_step_that_differs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    initialize.create_project(
        SimpleNamespace(name="bank-demo", path=str(tmp_path), force=False, template="mainframe", git_init=False),
        show_next_steps=False,
        pick_template=False,
    )
    project_dir = tmp_path / "bank-demo"
    out_dir = project_dir / "execution_output"

    with MockTn3270Server(tn3270e=True) as server:
        monkeypatch.setenv("MAINFRAME_URL", server.url)
        assert execute.run_project(str(project_dir), use_printer=False, repeat=3) is True

        trace = (out_dir / "runs.jsonl").read_text(encoding="utf-8")
        assert "SYS1" not in trace
        steps = [row for row in map(json.loads, trace.splitlines()) if row["record"] == "step"]
        unobserved = {(row["path"][-1]["keyword"], phase) for row in steps for phase in ("before", "after") if row[phase] is None}
        assert unobserved == {("Launch App", "before"), ("Close And Terminate App", "after")}
        assert {row[phase]["source_kind"] for row in steps for phase in ("before", "after") if row[phase]} == {"tn3270_xml"}
        screens = Counter((row["case"], row["position"], row["after"]["fingerprint"]) for row in steps if row["kind"] == "test")
        assert list(screens.values()) == [3] * 14
        assert json.loads((out_dir / "flaky.json").read_text(encoding="utf-8"))["flaky"] == []

        # An empty option gets INVALID OPTION on the menu and CLEAR blanks it, so the host alternates the menu it shows.
        with (project_dir / "test_cases" / "test_cases.csv").open("a", encoding="utf-8") as cases:
            cases.write("Menu Error Toggle,Submit Empty Option\n")
        with (project_dir / "modules" / "modules.csv").open("a", encoding="utf-8") as modules:
            modules.write(
                "Submit Empty Option,Press Keycode,ENTER\n"
                "Submit Empty Option,Assert Presence,INVALID OPTION,1\n"
                "Submit Empty Option,Press Keycode,CLEAR\n"
            )
        assert execute.run_project(str(project_dir), use_printer=False, include=["Menu Error Toggle"], repeat=4) is False

    case, = json.loads((out_dir / "flaky.json").read_text(encoding="utf-8"))["flaky"]
    assert (case["case"], case["passing_runs"], case["failing_runs"]) == ("Menu Error Toggle", [1, 3], [2, 4])
    assert case["split"] == {
        "kind": "screen",
        "phase": "after",
        "path": [{"module": "Submit Empty Option", "occurrence": 1, "keyword": "Press Keycode", "index": 1}],
    }


def test_mainframe_repeat_reads_the_screen_an_enter_left_when_the_keyboard_stays_locked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    initialize.create_project(
        SimpleNamespace(name="bank-demo", path=str(tmp_path), force=False, template="mainframe", git_init=False),
        show_next_steps=False,
        pick_template=False,
    )
    project_dir = tmp_path / "bank-demo"
    config = project_dir / "config.yaml"
    config.write_text(
        config.read_text(encoding="utf-8").replace("settle_quiet_ms: 40", "settle_quiet_ms: 40\n        aid_timeout_ms: 500"),
        encoding="utf-8",
    )
    # HOLD makes the mock answer with a new menu screen but never unlock the keyboard, so ENTER fails with E0405.
    with (project_dir / "test_cases" / "test_cases.csv").open("a", encoding="utf-8") as cases:
        cases.write("Menu Hold,Submit Hold Option\n")
    with (project_dir / "modules" / "modules.csv").open("a", encoding="utf-8") as modules:
        modules.write("Submit Hold Option,Enter Text Using Keyboard,HOLD\nSubmit Hold Option,Press Keycode,ENTER\n")

    with MockTn3270Server(tn3270e=True) as server:
        monkeypatch.setenv("MAINFRAME_URL", server.url)
        assert execute.run_project(str(project_dir), use_printer=False, include=["Menu Hold"], repeat=2) is False

    trace = (project_dir / "execution_output" / "runs.jsonl").read_text(encoding="utf-8")
    # The second run fails already at typing HOLD, as the session's keyboard is still locked.
    enter, = (
        row for row in map(json.loads, trace.splitlines())
        if row["record"] == "step" and row["path"][-1]["module"] == "Submit Hold Option" and row["path"][-1]["index"] == 2
    )
    assert (enter["status"], enter["code"]) == ("FAIL", "E0405")
    assert enter["after"]["fingerprint"] != enter["before"]["fingerprint"]
