"""``/export`` writes the keywords a live session ran, failures and screens included, with secrets redacted."""
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from optics_framework.common.agent_core import Focus
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.models import ElementData
from optics_framework.common.nl_agent import AgentStep, ExecResult
from optics_framework.common.trajectory import NATURAL_LANGUAGE, SCHEMA_VERSION, TraceEntry, now_iso
from optics_framework.helper import live_tui
from optics_framework.helper.live import ActionStatus, LiveController

pytestmark = [pytest.mark.white_box, pytest.mark.usefixtures("pt_app_session")]


def _controller(tmp_path, keyword_map):
    ctrl = LiveController.__new__(LiveController)
    ctrl.keyword_map = keyword_map
    ctrl.folder_path = str(tmp_path)
    ctrl._artifacts_dir = str(tmp_path / "screenshots" / "session_1")
    ctrl._session_stamp = "2026-12-01T10-00-00"
    ctrl.session_id = "session-1"
    ctrl.recorded, ctrl.saved = [], True
    ctrl._trace, ctrl._trace_secrets, ctrl._thought, ctrl._screens_unsafe = [], set(), None, False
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
    assert document["schema_version"] == SCHEMA_VERSION
    assert document["session_id"] == "session-1"
    assert [(s["tool_calls"][0]["function_name"], s["extra"]["ok"]) for s in document["steps"]] == [
        ("launch_app", True), ("press_element", False)]
    assert result.path == os.path.join(str(tmp_path), "traces", "session_2026-12-01T10-00-00", "trajectory.json")
    assert result.screens == 2
    assert (Path(result.path).parent / "screens" / "step-0001.png").is_file()


def test_a_marked_secret_is_not_in_the_export(tmp_path):
    ctrl = _controller(tmp_path, {"use_token": lambda token: None})
    ctrl.run_keyword("use_token @:hunter22hunter")

    path = ctrl.export_trajectory(str(tmp_path / "out")).path

    assert "hunter22hunter" not in Path(path).read_text(encoding="utf-8")


def test_a_secret_given_as_a_named_argument_is_not_in_the_export(tmp_path):
    ctrl = _controller(tmp_path, {"use_token": lambda token: None})
    ctrl.run_keyword("use_token token=@:private-value")

    path = ctrl.export_trajectory(str(tmp_path / "out")).path

    assert "private-value" not in Path(path).read_text(encoding="utf-8")


def test_no_screen_is_exported_once_a_marked_value_was_typed(tmp_path):
    ctrl = _controller(tmp_path, {"launch_app": lambda: None, "use_token": lambda token: None})
    ctrl.run_keyword("launch_app")
    ctrl.run_keyword("use_token @:hunter22hunter")
    ctrl.run_keyword("launch_app")

    result = ctrl.export_trajectory(str(tmp_path / "out"))

    assert result.screens == 1
    assert result.screens_withheld
    assert not (Path(result.path).parent / "screens" / "step-0002.png").exists()


def test_a_screen_that_cannot_be_written_does_not_lose_the_keyword(tmp_path):
    ctrl = _controller(tmp_path, {"launch_app": lambda: None})
    blocker = tmp_path / "screenshots"
    blocker.write_text("a file where the screens folder should go", encoding="utf-8")

    result = ctrl.run_keyword("launch_app")

    assert result.status is ActionStatus.PASS
    assert ctrl.recorded == [("launch_app", [])]
    assert ctrl._trace[0].screen is None


def test_a_thought_that_no_keyword_used_does_not_reach_the_next_typed_keyword(tmp_path):
    ctrl = _controller(tmp_path, {"launch_app": lambda: None})
    ctrl._emit_nl_step(AgentStep(thought="I am done", action="done"), lambda _step: None)
    ctrl._emit_nl_step(AgentStep(thought="I am done", action="done", observation="done"), lambda _step: None)

    ctrl.run_keyword("launch_app")

    assert ctrl._trace[0].thought is None


def _nl_keyword_step(ran):
    return AgentStep(thought="type it", action="keyword", keyword="enter_text", params=["Password", "<hidden>"],
                     observation="PASS", exec_result=ExecResult(ok=True, elapsed=0.1), ran=ran)


def test_a_natural_language_step_keeps_the_value_its_keyword_returned(tmp_path):
    ctrl = _controller(tmp_path, {})
    ctrl._emit_nl_step(_nl_keyword_step(SimpleNamespace(result="42 items", typed="", secret=False)),
                       lambda _step: None)

    path = ctrl.export_trajectory(str(tmp_path / "out")).path

    assert "42 items" in Path(path).read_text(encoding="utf-8")


def test_a_password_typed_by_a_natural_language_step_is_not_in_the_export(tmp_path):
    ctrl = _controller(tmp_path, {})
    ctrl._trace.append(TraceEntry(timestamp=now_iso(), instruction="log in with the password hunter22hunter",
                                  origin=NATURAL_LANGUAGE))
    ctrl._emit_nl_step(_nl_keyword_step(SimpleNamespace(result=None, typed="hunter22hunter", secret=True)),
                       lambda _step: None)

    path = ctrl.export_trajectory(str(tmp_path / "out")).path

    assert "hunter22hunter" not in Path(path).read_text(encoding="utf-8")


def test_the_export_goes_to_the_folder_asked_for(tmp_path):
    ctrl = _controller(tmp_path, {"launch_app": lambda: None})
    ctrl.run_keyword("launch_app")
    assert Path(ctrl.export_trajectory(str(tmp_path / "mine")).path).parent == tmp_path / "mine"


def test_a_session_that_ran_nothing_has_nothing_to_export(tmp_path):
    ctrl = _controller(tmp_path, {})
    with pytest.raises(OpticsError) as caught:
        ctrl.export_trajectory()
    assert caught.value.code == Code.E0501


def test_the_export_command_is_listed_in_the_help():
    assert "/export" in live_tui._HELP_TEXT
