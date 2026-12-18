import asyncio
import json
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from prompt_toolkit.keys import Keys

from optics_framework.common import trajectory
from optics_framework.common.agent_core import Action, Call, Focus, Prepared, Step
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.models import ElementData
from optics_framework.common.nl_agent import AgentResult, AgentStep, NaturalLanguageAgent
from optics_framework.common.screen_snapshot import Verdict
from optics_framework.helper import live, live_tui
from optics_framework.helper.live import LiveController

pytestmark = [pytest.mark.white_box, pytest.mark.usefixtures("pt_app_session")]

STAMP = "2026-12-04T00-30-00"
ADD = {"text": "Add", "act": ["tap"], "bounds": [0, 0, 10, 10], "loc": '//button[@name="Add"]', "extra": {"class": "button"}}


class _Session(SimpleNamespace):
    """The parts of a live session a typed keyword reads: one device, its store, no driver."""

    def on_device(self, call, *args, **kwargs):
        return call(*args, **kwargs)


def _session(elements):
    return _Session(elements=elements, group=SimpleNamespace(elements=elements, devices={}))


def _controller(tmp_path, keyword_map, elements=None):
    ctrl = LiveController.__new__(LiveController)
    ctrl.keyword_map = keyword_map
    ctrl._action_keyword = None
    ctrl.recorded, ctrl.saved = [], True
    ctrl.trace = trajectory.Builder()
    ctrl.exported_steps = 0
    ctrl._focus = Focus()
    ctrl._elements_loaded = True
    ctrl.session = _session(elements or ElementData())
    ctrl.device, ctrl.config = None, SimpleNamespace(devices={})
    ctrl.session_id, ctrl.folder_path, ctrl._session_stamp = "live-1", str(tmp_path), STAMP
    ctrl._secret_names, ctrl._agent_elements, ctrl._typed_secrets = set(), set(), set()
    ctrl._stored_names, ctrl._unsaved_stores = set(), {}
    ctrl._artifacts_dir = str(tmp_path / "no_artifacts")
    return ctrl


class _TUIApp:
    def __init__(self):
        self.tasks = []
        self.exited = False

    def create_background_task(self, coro):
        self.tasks.append(asyncio.create_task(coro))

    def invalidate(self):
        pass

    def exit(self):
        self.exited = True

    async def finish(self):
        while self.tasks:
            await asyncio.wait_for(self.tasks.pop(0), 5)


def _tui(controller, monkeypatch):
    app = _TUIApp()
    monkeypatch.setattr(live_tui, "get_app", lambda: app)
    return live_tui.LiveTUI(controller), app


def _submit(tui, command):
    tui.input_buffer.text = command
    tui._on_enter()


def _press(tui, key):
    binding = tui.app.key_bindings.get_bindings_for_keys((key,))[-1]
    binding.handler(SimpleNamespace())


def _messages(tui):
    return "\n".join(entry.message or entry.raw for entry in tui.entries)


def _record_keyword(ctrl, monkeypatch, command="press_element //button"):
    monkeypatch.setattr(live, "read_screen", lambda _keywords, png=None: [dict(ADD)])
    ctrl.run_keyword(command)


def _not_found(element):
    raise OpticsError(Code.E0201, message=f"Element not found: {element}")


def _exported(ctrl, folder=""):
    return json.loads(Path(ctrl.export(folder)).read_text())


def test_every_typed_keyword_passed_or_failed_is_exported_as_run_without_a_model(tmp_path, monkeypatch):
    monkeypatch.setattr(live, "read_screen", lambda _keywords, png=None: [dict(ADD)])
    ctrl = _controller(tmp_path, {"press_element": lambda element: None, "get_text": _not_found})
    ctrl.run_keyword("press_element //button")
    ctrl.run_keyword("get_text //missing")
    ctrl.run_keyword("get_text ${undefined}")

    path = Path(ctrl.export())
    asked, pressed, asked_again, missed, _, unbound = json.loads(path.read_text())["steps"]

    assert path == tmp_path / "traces" / f"session_{STAMP}" / "trajectory.json"
    assert (asked["source"], asked["message"]) == ("user", "press_element //button")
    assert pressed["tool_calls"][0] == {"tool_call_id": "call-2-1", "function_name": "press_element", "arguments": {"params": ["//button"]}}
    assert pressed["llm_call_count"] == 0
    assert pressed["observation"]["results"][0]["content"].startswith("ok")
    assert asked_again["message"] == "get_text //missing"
    assert missed["observation"]["results"][0]["content"].startswith("FAIL")
    assert '"Add"' in pressed["observation"]["results"][0]["content"]
    assert '"Add"' in missed["observation"]["results"][0]["content"]
    assert unbound["observation"]["results"][0]["content"].startswith("FAIL")
    assert "tool_calls" not in unbound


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
    look = Action("run", target="e3", keyword="get_text")
    read = Step(look, True, Verdict("pass", (), (), None, False), result="Signed in as tok-9f3k2 on Pixel",
                prepared=Prepared(look, (Call("get_text", {"element": "//p[@id='who']"}),)))
    agent = MagicMock()
    agent.run.return_value = AgentResult("done", steps=[
        AgentStep("the add button opens the form", "keyword", ran=ran),
        AgentStep("the header names who is signed in", "keyword", ran=read),
    ])
    elements = ElementData(elements={"token": ["tok-9f3k2"]}, secrets={"tok-9f3k2"})
    ctrl = _controller(tmp_path, {}, elements)
    ctrl._action_keyword = MagicMock()
    monkeypatch.setattr(ctrl, "_get_nl_agent", lambda: agent)

    ctrl.run_natural_language("add an event", on_step=lambda _step: None)
    document = _exported(ctrl)
    asked, tapped, got, ended = document["steps"]

    assert (asked["source"], asked["message"]) == ("user", "add an event")
    assert tapped["reasoning_content"] == "the add button opens the form"
    assert tapped["tool_calls"][0]["function_name"] == "press_element"
    assert "result: Signed in as <redacted> on Pixel" in got["observation"]["results"][0]["content"]
    assert "tok-9f3k2" not in json.dumps(document)
    assert ended["message"] == "done"


def _types_unless_password(element, text, event_name=None):
    if "password" in element:
        _not_found(element)


def test_a_marked_value_a_secret_element_and_a_typed_secret_never_reach_the_export(tmp_path):
    elements = ElementData(elements={"password": ["hunter2-secret"]}, secrets={"hunter2-secret"})
    ctrl = _controller(tmp_path, {"enter_text": _types_unless_password}, elements)
    ctrl.run_keyword("enter_text //user @:pa55-word-x")
    ctrl.run_keyword("enter_text //pass hunter2-secret")
    ctrl.run_keyword("enter_text //input[@type='password'] zq9")
    ctrl.run_keyword("enter_text //input[@type='password'] k7w ${undefined}")
    ctrl.run_keyword("enter_text //input[@type='password'] act")
    ctrl.run_keyword("enter_text //note '@:q7 z8'")

    written = Path(ctrl.export()).read_text()
    messages = [step["message"] for step in json.loads(written)["steps"]]

    assert "pa55-word-x" not in written
    assert ("q7" in written, "z8" in written) == (False, False)
    assert "enter_text //note @:<redacted>" in messages
    assert "hunter2-secret" not in written
    assert "zq9" not in written
    assert "k7w" not in written
    assert "enter_text //input[@type=password] <redacted>" in messages


def test_a_secret_a_keyword_returns_as_json_is_written_as_redacted(tmp_path):
    secret = 'pa"ss-word'
    elements = ElementData(elements={"password": [secret]}, secrets={secret})
    ctrl = _controller(tmp_path, {"get_text": lambda element: json.dumps({"value": secret})}, elements)
    ctrl.run_keyword("get_text //p")

    (*_, read) = _exported(ctrl)["steps"]

    assert 'result: {"value": "<redacted>"}' in read["observation"]["results"][0]["content"]


@pytest.mark.parametrize("typed,secret", [("zq9", "zq9"), ("ab<redacted>9", "ab<redacted>9"), ("${pin}", "zq9")])
def test_a_secret_a_failed_keyword_typed_is_masked_on_the_screen_it_left(tmp_path, monkeypatch, typed, secret):
    pin = {"text": f"PIN {secret}", "act": [], "bounds": [0, 0, 40, 10], "loc": "//span", "extra": {"class": "label"}}
    monkeypatch.setattr(live, "read_screen", lambda _keywords, png=None: [pin])
    ctrl = _controller(tmp_path, {"enter_text": _types_unless_password}, ElementData(elements={"pin": [secret]}))
    ctrl.run_keyword(f"enter_text //input[@type='password'] {typed}")

    document = json.dumps(_exported(ctrl))

    assert "PIN" in document
    assert secret not in document


@pytest.mark.parametrize("unexpandable", ["", " ${undefined}"])
def test_a_keyword_on_a_screen_that_cannot_be_read_is_exported_without_what_it_would_type(
    tmp_path, monkeypatch, unexpandable,
):
    def unreadable(_keywords, png=None):
        raise OpticsError(Code.E0305, message="the camera does not see the screen")
    monkeypatch.setattr(live, "read_screen", unreadable)
    typed = []
    ctrl = _controller(tmp_path, {"enter_text": lambda element, text, event_name=None: typed.append(text)})

    result = ctrl.run_keyword(f"enter_text //name zq9{unexpandable}")
    document = _exported(ctrl)

    assert (result.status, typed) == (live.ActionStatus.FAIL, [])
    assert "zq9" not in json.dumps(document)
    assert "tool_calls" not in document["steps"][-1]


def test_an_export_goes_to_the_folder_a_person_names(tmp_path):
    ctrl = _controller(tmp_path, {"press_element": lambda element: None})
    ctrl.run_keyword("press_element //button")

    assert Path(ctrl.export("out/run1")) == tmp_path / "out" / "run1" / "trajectory.json"


@pytest.mark.parametrize("folder", ["../outside", "{elsewhere}"])
def test_an_export_outside_the_project_is_refused_before_anything_is_written(tmp_path, folder):
    project = tmp_path / "project"
    project.mkdir()
    ctrl = _controller(project, {"press_element": lambda element: None})
    ctrl.run_keyword("press_element //button")

    target = folder.format(elsewhere=tmp_path / "elsewhere")

    with pytest.raises(OpticsError) as refused:
        ctrl.export(target)

    assert refused.value.code == Code.E0501
    assert sorted(path.name for path in tmp_path.iterdir()) == ["project"]


def test_an_instruction_that_fails_keeps_what_its_agent_ran_and_why(tmp_path, monkeypatch):
    action = Action("tap", target="e2")
    ran = Step(action, True, Verdict("pass", (), (), None, False),
               prepared=Prepared(action, (Call("press_element", {"element": "//button[@name='Add']"}),)))

    sign_in = Action("type", target="e4", text="zq9")
    typed = Step(sign_in, False, Verdict("fail", (), (), None, False), typed="zq9", secret=True,
                 prepared=Prepared(sign_in, (Call("enter_text", {"element": "//input[@type='password']", "text": "zq9"}),)))

    def run(instruction, on_step, should_abort):
        chosen = AgentStep("the add button opens the form", "keyword")
        on_step(chosen)
        chosen.ran = ran
        on_step(chosen)
        on_step(AgentStep("the code goes in the password field", "keyword", ran=typed))
        raise OpticsError(Code.E0401, message="the model reply was cut off")
    agent = MagicMock()
    agent.run.side_effect = run
    setups = iter([OpticsError(Code.E0501, message="no LLM is configured"), agent])

    def next_agent():
        made = next(setups)
        if isinstance(made, Exception):
            raise made
        return made
    ctrl = _controller(tmp_path, {})
    ctrl._action_keyword = MagicMock()
    monkeypatch.setattr(ctrl, "_get_nl_agent", next_agent)

    ctrl.run_natural_language("open settings", on_step=lambda _step: None)
    ctrl.run_natural_language("sign in with code zq9", on_step=lambda _step: None)
    document = _exported(ctrl)
    asked, no_agent, asked_again, tapped, _, broke = document["steps"]

    assert (asked["message"], asked_again["message"]) == ("open settings", "sign in with code <redacted>")
    assert "zq9" not in json.dumps(document)
    assert "no LLM is configured" in no_agent["message"]
    assert tapped["reasoning_content"] == "the add button opens the form"
    assert "the model reply was cut off" in broke["message"]
    assert ctrl.recorded == []


def test_nothing_to_export_says_what_to_do_first(tmp_path):
    ctrl = _controller(tmp_path, {})

    with pytest.raises(OpticsError, match="run a keyword or an instruction first"):
        ctrl.export()


@pytest.mark.parametrize(
    "trigger",
    [
        pytest.param("/quit", id="quit"),
        pytest.param("/exit", id="exit"),
        pytest.param(Keys.ControlD, id="ctrl-d"),
        pytest.param(Keys.ControlC, id="idle-ctrl-c"),
    ],
)
def test_quit_warns_about_unexported_steps_and_a_second_quit_exits(tmp_path, monkeypatch, trigger):
    async def journey():
        ctrl = _controller(tmp_path, {"press_element": lambda element: None})
        _record_keyword(ctrl, monkeypatch)
        ctrl.save("Case", "Actions")
        tui, app = _tui(ctrl, monkeypatch)

        if trigger in ("/quit", "/exit"):
            _submit(tui, trigger)
        else:
            _press(tui, trigger)

        warning = _messages(tui)
        assert app.exited is False
        assert "2 trajectory step(s) are not exported" in warning
        assert "Use /export [folder] to keep them" in warning
        _submit(tui, "/quit")
        assert app.exited is True

    asyncio.run(journey())


def test_quit_warns_once_for_unsaved_recording_and_unexported_steps(tmp_path, monkeypatch):
    ctrl = _controller(tmp_path, {"press_element": lambda element: None})
    _record_keyword(ctrl, monkeypatch, "press_element //secret-widget")
    tui, app = _tui(ctrl, monkeypatch)

    _submit(tui, "/quit")

    warning = _messages(tui)
    assert app.exited is False
    assert warning.count("recorded step(s) are unsaved") == 1
    assert warning.count("trajectory step(s) are not exported") == 1
    assert "1 recorded step(s) are unsaved" in warning
    assert "2 trajectory step(s) are not exported" in warning
    assert "Use /save <test_case> <module_name> to keep them" in warning
    assert "Use /export [folder] to keep them" in warning
    assert "secret-widget" not in warning
    _submit(tui, "/quit")
    assert app.exited is True


def test_successful_export_clears_only_trajectory_warning_until_save(tmp_path, monkeypatch):
    async def journey():
        ctrl = _controller(tmp_path, {"press_element": lambda element: None})
        _record_keyword(ctrl, monkeypatch)
        tui, app = _tui(ctrl, monkeypatch)

        _submit(tui, "/export")
        await app.finish()
        assert "Exported 2 trajectory step(s)" in _messages(tui)

        _submit(tui, "/quit")
        warning = _messages(tui)
        assert app.exited is False
        assert "recorded step(s) are unsaved" in warning
        assert "trajectory step(s) are not exported" not in warning

        _submit(tui, "/save Case Actions")
        _submit(tui, "/quit")
        assert app.exited is True

    asyncio.run(journey())


def test_quit_counts_only_steps_added_after_the_last_export(tmp_path, monkeypatch):
    async def journey():
        ctrl = _controller(tmp_path, {"press_element": lambda element: None})
        _record_keyword(ctrl, monkeypatch)
        tui, app = _tui(ctrl, monkeypatch)

        _submit(tui, "/export")
        await app.finish()
        _submit(tui, "/save First Actions")
        _record_keyword(ctrl, monkeypatch)
        _submit(tui, "/save Second Actions")
        _submit(tui, "/quit")

        warning = _messages(tui)
        assert app.exited is False
        assert "2 trajectory step(s) are not exported" in warning
        assert "4 trajectory step(s) are not exported" not in warning

    asyncio.run(journey())


def test_quit_warns_again_after_a_command_resumes_the_session(tmp_path, monkeypatch):
    async def journey():
        ctrl = _controller(tmp_path, {"press_element": lambda element: None})
        _record_keyword(ctrl, monkeypatch)
        tui, app = _tui(ctrl, monkeypatch)

        _submit(tui, "/quit")
        assert app.exited is False
        assert "2 trajectory step(s) are not exported" in _messages(tui)

        _submit(tui, "/export")
        await app.finish()
        _record_keyword(ctrl, monkeypatch)
        _submit(tui, "/quit")

        warning = _messages(tui)
        assert app.exited is False
        assert warning.count("trajectory step(s) are not exported") == 2
        _submit(tui, "/quit")
        assert app.exited is True

    asyncio.run(journey())


def test_failed_export_keeps_the_quit_warning(tmp_path, monkeypatch):
    async def journey():
        ctrl = _controller(tmp_path, {"press_element": lambda element: None})
        _record_keyword(ctrl, monkeypatch, "press_element //secret-widget")
        tui, app = _tui(ctrl, monkeypatch)

        _submit(tui, "/export ../outside")
        await app.finish()
        assert "Export failed" in _messages(tui)
        _submit(tui, "/quit")

        warning = _messages(tui)
        assert app.exited is False
        assert "2 trajectory step(s) are not exported" in warning
        assert "secret-widget" not in warning
        _submit(tui, "/quit")
        assert app.exited is True

    asyncio.run(journey())


def test_an_instruction_whose_keyword_loses_the_session_exports_that_keyword(tmp_path, monkeypatch):
    def reply(prompt, schema, **_kwargs):
        add = re.search(r'(e\d+) button "Add"', prompt).group(1)
        return {"last_step": "none", "thought": "the add button opens the form", "action": "tap", "target": add}

    def lose(keyword, params):
        raise OpticsError(Code.E0106, message="The browser closed")
    agent = NaturalLanguageAgent(SimpleNamespace(generate_json=reply), lambda: b"", lambda _png: [dict(ADD)], lose,
                                 {"press_element": lambda element: None})
    ctrl = _controller(tmp_path, {})
    ctrl._action_keyword = MagicMock()
    monkeypatch.setattr(ctrl, "_get_nl_agent", lambda: agent)

    shown = []
    ctrl.run_natural_language("add an event", on_step=shown.append)
    asked, tapped, ended = _exported(ctrl)["steps"]
    result = tapped["observation"]["results"][0]["content"]
    (tried,) = [step.result for step in shown if step.kind is live.NLStepKind.KEYWORD]

    assert [call["function_name"] for call in tapped["tool_calls"]] == ["press_element"]
    assert result.startswith("FAIL")
    assert "E0106" in result
    assert "Driver session lost" in ended["message"]
    assert (tried.keyword, tried.params) == ("press_element", ['//button[@name="Add"]'])
