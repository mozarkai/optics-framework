import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from optics_framework.common import trajectory
from optics_framework.common.agent_core import Action, Call, Focus, Prepared, Step
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.models import ElementData
from optics_framework.common.nl_agent import AgentResult, AgentStep
from optics_framework.common.screen_snapshot import Verdict
from optics_framework.helper.live import LiveController

pytestmark = [pytest.mark.white_box, pytest.mark.usefixtures("pt_app_session")]

STAMP = "2026-12-04T00-30-00"


def _controller(tmp_path, keyword_map, elements=None):
    ctrl = LiveController.__new__(LiveController)
    ctrl.keyword_map = keyword_map
    ctrl._action_keyword = None
    ctrl.recorded, ctrl.saved = [], True
    ctrl.trace = trajectory.Builder()
    ctrl._focus = Focus()
    ctrl._elements_loaded = True
    ctrl.session = SimpleNamespace(elements=elements or ElementData())
    ctrl.session_id, ctrl.folder_path, ctrl._session_stamp = "live-1", str(tmp_path), STAMP
    ctrl._secret_names, ctrl._agent_elements = set(), set()
    return ctrl


def _not_found(element):
    raise OpticsError(Code.E0201, message=f"Element not found: {element}")


def _exported(ctrl, folder=""):
    return json.loads(Path(ctrl.export(folder)).read_text())


def test_every_typed_keyword_passed_or_failed_is_exported_as_run_without_a_model(tmp_path):
    ctrl = _controller(tmp_path, {"press_element": lambda element: None, "get_text": _not_found})
    ctrl.run_keyword("press_element //button")
    ctrl.run_keyword("get_text //missing")

    path = Path(ctrl.export())
    asked, pressed, asked_again, missed = json.loads(path.read_text())["steps"]

    assert path == tmp_path / "traces" / f"session_{STAMP}" / "trajectory.json"
    assert (asked["source"], asked["message"]) == ("user", "press_element //button")
    assert pressed["tool_calls"][0] == {"tool_call_id": "call-2-1", "function_name": "press_element", "arguments": {"params": ["//button"]}}
    assert pressed["llm_call_count"] == 0
    assert pressed["observation"]["results"][0]["content"].startswith("ok")
    assert asked_again["message"] == "get_text //missing"
    assert missed["observation"]["results"][0]["content"].startswith("FAIL")


def test_a_heal_inside_a_typed_keyword_is_embedded_under_it(tmp_path):
    def heals(element):
        trajectory.report_heal(trajectory.heal_document(f"press_element {element}", True, "Healed.", [], 1.0))
    ctrl = _controller(tmp_path, {"press_element": heals})
    ctrl.run_keyword("press_element //button")

    document = _exported(ctrl)

    assert document["steps"][1]["observation"]["results"][0]["subagent_trajectory_ref"] == [{"trajectory_id": "heal-1"}]
    assert document["subagent_trajectories"][0]["extra"]["intent"] == "press_element //button"


def test_an_instruction_keeps_each_step_its_agent_ran_with_the_thought_before_it(tmp_path, monkeypatch):
    action = Action("tap", target="e2")
    ran = Step(action, True, Verdict("pass", (), (), None, False),
               prepared=Prepared(action, (Call("press_element", {"element": "//button[@name='Add']"}),)))
    agent = MagicMock()
    agent.run.return_value = AgentResult("done", steps=[AgentStep("the add button opens the form", "keyword", ran=ran)])
    ctrl = _controller(tmp_path, {})
    ctrl._action_keyword = MagicMock()
    monkeypatch.setattr(ctrl, "_get_nl_agent", lambda: agent)

    ctrl.run_natural_language("add an event", on_step=lambda _step: None)
    asked, tapped, ended = _exported(ctrl)["steps"]

    assert (asked["source"], asked["message"]) == ("user", "add an event")
    assert tapped["reasoning_content"] == "the add button opens the form"
    assert tapped["tool_calls"][0]["function_name"] == "press_element"
    assert ended["message"] == "done"


def test_a_marked_value_and_a_secret_element_never_reach_the_export(tmp_path):
    elements = ElementData(elements={"password": ["hunter2-secret"]}, secrets={"hunter2-secret"})
    ctrl = _controller(tmp_path, {"enter_text": lambda element, text: None}, elements)
    ctrl.run_keyword("enter_text //user @:pa55-word-x")
    ctrl.run_keyword("enter_text //pass hunter2-secret")

    written = Path(ctrl.export()).read_text()

    assert "pa55-word-x" not in written
    assert "hunter2-secret" not in written


def test_an_export_goes_to_the_folder_a_person_names(tmp_path):
    ctrl = _controller(tmp_path, {"press_element": lambda element: None})
    ctrl.run_keyword("press_element //button")

    assert Path(ctrl.export("out/run1")) == tmp_path / "out" / "run1" / "trajectory.json"


def test_nothing_to_export_says_what_to_do_first(tmp_path):
    ctrl = _controller(tmp_path, {})

    with pytest.raises(OpticsError, match="run a keyword or an instruction first"):
        ctrl.export()
