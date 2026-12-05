"""End-to-end sample template and CLI journey tests for Mainframe (TN3270)."""

from __future__ import annotations

import ast
import os
from pathlib import Path
import subprocess  # nosec B404 - invokes local pytest in an isolated subprocess
import sys
from types import SimpleNamespace
import threading
import xml.etree.ElementTree as ET

import cv2
import pytest

from optics_framework.helper import doctor, execute, generate, initialize
from optics_framework.samples.mainframe.mock_mainframe import MockTn3270Server, main


def test_mainframe_sample_init_doctor_dryrun_execute_and_generate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert "mainframe" in initialize.available_templates()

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

        # Port bind failure propagates cleanly instead of hanging.
        with pytest.raises(OSError, match=r".+"):
            with MockTn3270Server(host="127.0.0.1", port=server.port):
                pass


def test_mock_mainframe_public_cli_execution(capsys: pytest.CaptureFixture[str]) -> None:
    stop = threading.Event()
    stop.set()
    main(["--host", "127.0.0.1", "--port", "0"], stop_event=stop)
    captured = capsys.readouterr().out
    assert "SimBank TN3270E listening at tn3270://127.0.0.1:" in captured

    stop_basic = threading.Event()
    stop_basic.set()
    main(["--host", "127.0.0.1", "--port", "0", "--basic", "--no-broadcast"], stop_event=stop_basic)
    basic_out = capsys.readouterr().out
    assert "SimBank TN3270 listening at tn3270://127.0.0.1:" in basic_out
