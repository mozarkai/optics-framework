"""End-to-end sample template and CLI journey tests for Mainframe (TN3270)."""

from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace
import threading
import xml.etree.ElementTree as ET

import cv2
import pytest

from optics_framework.helper import doctor, execute, generate, initialize
from optics_framework.samples.mainframe.mock_mainframe import MockTn3270Server, _parse_args, main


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
        monkeypatch.setenv("MAINFRAME_HOST", "127.0.0.1")
        monkeypatch.setenv("MAINFRAME_PORT", str(server.port))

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


def test_mock_mainframe_cli_arg_parsing_and_main(capsys: pytest.CaptureFixture[str]) -> None:
    defaults = _parse_args([])
    assert (defaults.host, defaults.port, defaults.basic, defaults.no_broadcast) == ("127.0.0.1", 3270, False, False)

    custom = _parse_args(["--host", "127.0.0.1", "--port", "3271", "--basic", "--no-broadcast"])
    assert (custom.host, custom.port, custom.basic, custom.no_broadcast) == ("127.0.0.1", 3271, True, True)

    stop = threading.Event()
    stop.set()
    main(["--host", "127.0.0.1", "--port", "0"], stop_event=stop)
    captured = capsys.readouterr().out
    assert "SimBank TN3270E listening at tn3270://127.0.0.1:" in captured
