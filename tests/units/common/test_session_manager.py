import tempfile
from xml.etree import ElementTree

import pytest

from optics_framework.common.config_handler import Config
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.session_manager import SessionManager
from optics_framework.helper.execute import run_project


def test_a_session_that_cannot_start_leaves_nothing_behind(tmp_path, monkeypatch):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "temp"))
    (tmp_path / "temp").mkdir()
    output = str(tmp_path / "output")
    manager = SessionManager()
    config = Config(driver_sources=[{"nodriver": {"enabled": True}}], execution_output_path=output)
    with pytest.raises(OpticsError) as caught:
        manager.create_session(config, None, None, None, None)
    assert caught.value.code == Code.E0601
    assert list((tmp_path / "temp").iterdir()) == []

    # dry_run (open_devices=False) also refuses an unknown driver name with E0601.
    with pytest.raises(OpticsError) as dry_caught:
        manager.create_session(config, None, None, None, None, open_devices=False)
    assert dry_caught.value.code == Code.E0601

    session_id = manager.create_session(Config(execution_output_path=output), None, None, None, None)
    manager.terminate_session(session_id)
    assert sorted(path.name for path in (tmp_path / "output").glob("junit_output*.xml")) == ["junit_output.xml"]


def test_non_optics_error_during_connect_wraps_as_e0102_and_errors_in_junit(tmp_path, monkeypatch):
    monkeypatch.setenv("OPTICS_SKIP_PREFLIGHT", "1")
    (tmp_path / "config.yaml").write_text(
        "save_captures: false\n"
        "devices:\n"
        "  PH1:\n    driver_sources:\n      - playwright: {enabled: true}\n"
        "  PH2:\n    driver_sources:\n      - playwright: {enabled: true}\n"
    )
    (tmp_path / "test_cases.csv").write_text("test_case,test_step,device\nRide,Step,PH1\nRide,Step,PH2\n")
    (tmp_path / "modules.csv").write_text("module_name,module_step\nStep,Close And Terminate App\n")

    from optics_framework.engines.drivers.playwright import Playwright

    calls = 0

    def boom(self):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("Activity .Main does not exist")
        return None

    monkeypatch.setattr(Playwright, "connect", boom)
    monkeypatch.setattr(Playwright, "terminate", lambda self, event_name=None: None)
    passed = run_project(str(tmp_path), use_printer=False)
    root = ElementTree.parse(tmp_path / "execution_output" / "junit_output.xml").getroot()
    case = root.find(".//testcase")
    error = case.find("error") if case is not None else None
    assert passed is False
    assert error is not None
    assert error.get("code") == Code.E0102.value
    assert "Device PH2 did not connect" in (error.get("message") or "")
