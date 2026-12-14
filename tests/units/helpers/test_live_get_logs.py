import asyncio
from types import SimpleNamespace

import pytest
from prompt_toolkit.keys import Keys

from optics_framework.api.app_management import AppManagement
from optics_framework.common.agent_core import Focus
from optics_framework.common.nl_agent import NaturalLanguageAgent
from optics_framework.common.session_logs import log_record
from optics_framework.helper import live_tui
from optics_framework.helper.live import LiveController
from tests.units.fakes import ScriptedModel

pytestmark = [pytest.mark.white_box, pytest.mark.usefixtures("pt_app_session")]


def _get_logs(messages):
    keywords = AppManagement.__new__(AppManagement)
    keywords.driver = SimpleNamespace(read_logs=lambda since_last_call: [
        log_record("console", level, message) for level, message in messages
    ])
    return keywords.get_logs


def _controller(keyword_map, session):
    ctrl = LiveController.__new__(LiveController)
    ctrl.keyword_map = keyword_map
    ctrl._action_keyword = None
    ctrl.recorded = []
    ctrl.saved = True
    ctrl._focus = Focus()
    ctrl._elements_loaded = True
    ctrl.session = session
    return ctrl


class _FakeApp:
    def __init__(self):
        self.output = SimpleNamespace(get_size=lambda: SimpleNamespace(rows=40, columns=100))
        self.tasks = []

    def invalidate(self):
        pass

    def create_background_task(self, coro):
        self.tasks.append(asyncio.create_task(coro))


@pytest.mark.parametrize("ai", [False, True], ids=["typed", "agent"])
def test_get_logs_shows_the_lines_it_read_under_its_entry(monkeypatch, driverless_session, ai):
    ctrl = _controller(
        {"get_logs": _get_logs([("info", "cart loaded"), ("error", "checkout failed")])}, driverless_session(),
    )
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


def _log_rows_in_next_prompt(messages):
    """The lines under LAST STEP in the prompt after the agent ran Get Logs over ``messages``."""
    get_logs = _get_logs(messages)
    model = ScriptedModel(
        {"thought": "Read the logs.", "action": "keyword", "keyword": "get_logs"},
        {"thought": "The checkout failed.", "action": "fail"},
    )
    agent = NaturalLanguageAgent(
        model, lambda: b"", lambda png: [], lambda keyword, params: (get_logs(**params), None),
        {"get_logs": get_logs},
    )

    agent.run("why did checkout fail")

    last_step = model.prompts[1].split("LAST STEP: ", 1)[1].split("\nHISTORY:", 1)[0]
    return last_step.splitlines()[1:]


def test_the_agent_reads_the_lines_get_logs_fetched_in_its_next_prompt():
    rows = _log_rows_in_next_prompt([("info", "cart loaded"), ("error", "checkout failed")])

    assert rows == ["2 log lines, oldest first", "  info console: cart loaded", "  error console: checkout failed"]


@pytest.mark.parametrize(("messages", "heading", "newest"), [
    pytest.param(
        [("error", "checkout failed " * 120)], "1 log lines, oldest first", "  error console: checkout failed checkout",
        id="one-line-longer-than-the-room-is-cut",
    ),
    pytest.param(
        [("info", f"cart step {n} " * 5) for n in range(60)] + [("error", "checkout failed")],
        "61 log lines, oldest first; the newest ", "  error console: checkout failed",
        id="many-lines-keep-the-newest",
    ),
])
def test_the_log_lines_in_the_agents_prompt_fit_its_room(messages, heading, newest):
    rows = _log_rows_in_next_prompt(messages)

    assert len("\n".join(rows)) <= 1500
    assert rows[0].startswith(heading)
    assert rows[-1].startswith(newest)
    assert rows[-1].endswith("…") == (len(messages) == 1)
