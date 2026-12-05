import asyncio
from types import SimpleNamespace

import pytest
from prompt_toolkit.keys import Keys

from optics_framework.api.app_management import AppManagement
from optics_framework.api.flow_control import raw_params
from optics_framework.common import test_context
from optics_framework.common.agent_core import Focus
from optics_framework.common.error import Code
from optics_framework.common.models import ElementData
from optics_framework.common.nl_agent import NaturalLanguageAgent
from optics_framework.common.session_logs import log_record
from optics_framework.helper import live_tui
from optics_framework.helper.live import ActionStatus, LiveController
from tests.units.fakes import ScriptedModel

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
        self.tasks = []

    def exit(self):
        self.exited = True

    def invalidate(self):
        pass

    def create_background_task(self, coro):
        self.tasks.append(asyncio.create_task(coro))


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


@pytest.mark.parametrize("ai", [False, True], ids=["typed", "agent"])
def test_get_logs_shows_the_lines_it_read_under_its_entry(monkeypatch, ai):
    keywords = AppManagement.__new__(AppManagement)
    keywords.driver = SimpleNamespace(read_logs=lambda since_last_call: [
        log_record("console", "info", "cart loaded"), log_record("console", "error", "checkout failed"),
    ])
    ctrl = _controller({"get_logs": keywords.get_logs})
    ctrl._action_keyword = SimpleNamespace(ai_self_heal_enabled=False, _start_popup_run=lambda: None)
    ctrl._nl_available = True
    ctrl._nl_agent = NaturalLanguageAgent(
        ScriptedModel({"action": "keyword", "keyword": "get_logs"}, {"action": "fail"}),
        lambda: b"", lambda png: [], ctrl._agent_call, ctrl.keyword_map,
    )
    tui = live_tui.LiveTUI(ctrl)
    app = _FakeApp()
    monkeypatch.setattr(live_tui, "get_app", lambda: app)

    async def run():
        if ai:
            tui.app.key_bindings.get_bindings_for_keys((Keys.ControlN,))[-1].handler(SimpleNamespace())
        tui._submit("why did checkout fail" if ai else "Get Logs")
        while app.tasks:
            await asyncio.wait_for(app.tasks.pop(0), 5)
    asyncio.run(run())

    lines = [line.strip() for line in "".join(text for _style, text in tui._render_history()).splitlines()]
    shown = lines.index("2 log lines, oldest first")
    assert lines[shown:shown + 3] == ["2 log lines, oldest first", "info console: cart loaded", "error console: checkout failed"]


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
