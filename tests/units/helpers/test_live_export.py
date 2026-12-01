"""``/export`` writes the keywords a live session ran, failures and screens included, with secrets redacted."""
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from optics_framework.common.agent_core import Focus
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.models import ElementData
from optics_framework.common.trajectory import SCHEMA_VERSION
from optics_framework.helper import live_tui
from optics_framework.helper.live import LiveController

pytestmark = [pytest.mark.white_box, pytest.mark.usefixtures("pt_app_session")]


def _controller(tmp_path, keyword_map):
    ctrl = LiveController.__new__(LiveController)
    ctrl.keyword_map = keyword_map
    ctrl.folder_path = str(tmp_path)
    ctrl._artifacts_dir = str(tmp_path / "screenshots" / "session_1")
    ctrl._session_stamp = "2026-12-01T10-00-00"
    ctrl.session_id = "session-1"
    ctrl.recorded, ctrl.saved = [], True
    ctrl._trace, ctrl._trace_secrets, ctrl._thought = [], set(), None
    ctrl._focus = Focus()
    ctrl._elements_loaded = True
    ctrl.session = SimpleNamespace(elements=ElementData())
    ctrl._action_keyword = SimpleNamespace(
        _start_popup_run=lambda: None,
        strategy_manager=SimpleNamespace(capture_screenshot_bytes=lambda: b"\x89PNG\r\n\x1a\n",
                                         get_interactive_elements=lambda *args, **kwargs: []),
    )
    return ctrl


def _failing(element):
    raise RuntimeError(f"no {element}")


def test_an_export_holds_every_keyword_that_ran_passed_or_failed(tmp_path):
    ctrl = _controller(tmp_path, {"launch_app": lambda: None, "press_element": _failing})
    ctrl.run_keyword("launch_app")
    ctrl.run_keyword("press_element Pay")

    result = ctrl.export_trajectory()

    document = json.loads(Path(result.path).read_text(encoding="utf-8"))
    assert document["schema_version"] == SCHEMA_VERSION and document["session_id"] == "session-1"
    assert [(s["tool_calls"][0]["function_name"], s["extra"]["ok"]) for s in document["steps"]] == [
        ("launch_app", True), ("press_element", False)]
    assert result.path == os.path.join(str(tmp_path), "traces", "session_2026-12-01T10-00-00", "trajectory.json")
    assert result.screens == 2 and (Path(result.path).parent / "screens" / "step-0001.png").is_file()


def test_a_marked_secret_is_not_in_the_export(tmp_path):
    ctrl = _controller(tmp_path, {"use_token": lambda token: None})
    ctrl.run_keyword("use_token @:hunter22hunter")

    path = ctrl.export_trajectory(str(tmp_path / "out")).path

    assert "hunter22hunter" not in Path(path).read_text(encoding="utf-8")


def test_the_export_goes_to_the_folder_asked_for(tmp_path):
    ctrl = _controller(tmp_path, {"launch_app": lambda: None})
    ctrl.run_keyword("launch_app")
    assert Path(ctrl.export_trajectory(str(tmp_path / "mine")).path).parent == tmp_path / "mine"


def test_a_session_that_ran_nothing_has_nothing_to_export(tmp_path):
    with pytest.raises(OpticsError) as caught:
        _controller(tmp_path, {}).export_trajectory()
    assert caught.value.code == Code.E0501


def test_the_export_command_is_listed_in_the_help():
    assert "/export" in live_tui._HELP_TEXT
