from types import SimpleNamespace

import pytest

from optics_framework.api.flow_control import raw_params
from optics_framework.common import test_context, utils
from optics_framework.common.agent_core import Focus
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.models import ElementData
from optics_framework.helper import live_tui
from optics_framework.helper.live import ActionStatus, LiveController

pytestmark = [pytest.mark.white_box, pytest.mark.usefixtures("pt_app_session")]


class _Recorder:
    def __init__(self):
        self.calls = []

    def __call__(self, *args, **kwargs):
        self.calls.append((args, kwargs))


def _launch_stub(url, timeout="30"):
    """Stand-in whose signature can't accept three positional args."""
    raise AssertionError("should never be called")


def _controller(keyword_map):
    ctrl = LiveController.__new__(LiveController)
    ctrl.keyword_map = keyword_map
    ctrl._action_keyword = None
    ctrl.recorded = []
    ctrl.saved = True
    ctrl._focus = Focus()
    ctrl._elements_loaded = True
    ctrl.session = SimpleNamespace(elements=ElementData())
    return ctrl


def test_a_live_keyword_sees_the_suite_name_of_its_locator():
    seen = []
    ctrl = _controller({"press_element": lambda element: seen.append(test_context.element_names.get({}).get(element))})
    ctrl.session = SimpleNamespace(elements=ElementData(elements={"login_button": ["//login"]}))

    assert ctrl.run_keyword("press_element ${login_button}").status is ActionStatus.PASS
    assert seen == ["login_button"]


def test_an_agent_call_keeps_the_suite_name_when_other_params_follow():
    seen = []
    ctrl = _controller({"press_element": lambda element, timeout: seen.append(test_context.element_names.get({}).get(element))})
    ctrl.session = SimpleNamespace(elements=ElementData(elements={"login_button": ["//login"]}))

    ctrl._agent_call("press_element", {"element": "${login_button}", "timeout": "5"})

    assert seen == ["login_button"]


def test_an_agent_call_tries_an_elements_locators_in_turn_as_rule_all_needs_one_of_them():
    seen = []

    @utils.looks_for_any_locator
    def assert_presence(elements, timeout_str="30", rule="any"):
        seen.append((elements, rule))
        if elements == "//old":
            raise OpticsError(Code.E0201, message="not on the screen")

    ctrl = _controller({"assert_presence": assert_presence})
    ctrl.session.elements.elements["pay"] = ["//old", "Pay"]
    ctrl._agent_call("assert_presence", {"elements": "${pay}", "rule": "all"})
    assert seen == [("//old", "all"), ("Pay", "all")]


def test_a_live_keyword_gets_its_raw_params_unresolved():
    seen = []

    @raw_params(0, 1)
    def evaluate(expression, target=None):
        seen.append((expression, target))

    ctrl = _controller({"evaluate": evaluate})

    assert ctrl.run_keyword("evaluate ${total} target=${result}").status is ActionStatus.PASS
    assert seen == [("${total}", "${result}")]


def test_an_undefined_live_element_fails_as_e0901():
    result = _controller({"press_element": lambda element: None}).run_keyword("press_element ${missing}")

    assert result.status is ActionStatus.FAIL
    assert result.error.code is Code.E0901


def test_type_error_surfaces_as_friendly_signature_hint():
    ctrl = _controller({"launch_app": _launch_stub})

    result = ctrl.run_keyword("launch_app one two three")

    assert result.status is ActionStatus.FAIL
    assert result.message == (
        "Couldn't run 'launch_app': expected <url> [timeout] — "
        "check `optics list` or Tab-complete for the signature."
    )


def test_unknown_keyword_suggests_closest_match():
    ctrl = _controller({"launch_app": _Recorder()})

    result = ctrl.run_keyword("launche_app now")

    assert result.status is ActionStatus.FAIL
    assert result.message.endswith(" Did you mean 'launch_app'?")
    assert result.message.startswith("Unknown keyword: 'launche_app now'")


class _FakeApp:
    def __init__(self, rows=40, columns=100):
        self.exited = False
        self.output = SimpleNamespace(
            get_size=lambda: SimpleNamespace(rows=rows, columns=columns)
        )

    def exit(self):
        self.exited = True

    def invalidate(self):
        pass


def _tui_with_stubbed_app(monkeypatch, rows=40, columns=100):
    """A real LiveTUI over a bare controller; get_app/_info stubbed so no tty is needed."""
    controller = SimpleNamespace(saved=True, recorded=[])
    tui = live_tui.LiveTUI(controller)
    app = _FakeApp(rows=rows, columns=columns)
    messages: list[str] = []
    monkeypatch.setattr(live_tui, "get_app", lambda: app)
    monkeypatch.setattr(tui, "_info", lambda msg, raw="": messages.append(msg))
    return tui, app, messages


@pytest.mark.parametrize("word", ["quit", "exit", "Quit"])
def test_bare_quit_and_exit_behave_like_slash_quit(monkeypatch, word):
    tui, app, messages = _tui_with_stubbed_app(monkeypatch)

    tui._submit(word)

    assert app.exited is True
    assert messages == []


def _popup_text(tui) -> str:
    return "".join(text for _style, text in tui._render_popup())


def test_help_popup_fits_a_short_terminal_by_scrolling(monkeypatch):
    tui, _app, _messages = _tui_with_stubbed_app(monkeypatch, rows=12)

    tui._submit("/help")
    layout = tui._popup_layout()
    assert layout.visible == tui._popup_viewport()[0] - 1  # one row for the indicator
    for _ in range(layout.max_scroll):
        tui._scroll_popup(1)

    assert "Press Esc to close this help." in _popup_text(tui)


def test_short_popup_renders_without_a_scroll_indicator(monkeypatch):
    tui, _app, _messages = _tui_with_stubbed_app(monkeypatch)

    tui.open_popup("Elements", " No named elements found in this project. ")

    assert _popup_text(tui) == " No named elements found in this project. "
