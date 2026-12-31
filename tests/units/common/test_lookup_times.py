"""Lookup seconds reach the tree printer and the live controller's results."""
import io

import pytest
from rich.console import Console

from optics_framework.common import keyword_outcome, trajectory
from optics_framework.common.agent_core import Focus
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.models import ElementData
from optics_framework.common.runner import printers
from optics_framework.common.runner.printers import KeywordResult, ModuleResult, TerminalWidthProvider, TreeResultPrinter
# Aliased so pytest does not collect it.
from optics_framework.common.runner.printers import TestCaseResult as _TestCaseResult
from optics_framework.helper import live_tui
from optics_framework.helper.live import ActionResult, ActionStatus, LiveController


class TextElementStrategy:
    """Named like the real strategy so keyword_outcome labels it ``Text``."""


def _tree(monkeypatch, lookup_s):
    monkeypatch.setenv("COLUMNS", "200")
    console = Console(record=True, width=200, file=io.StringIO())
    monkeypatch.setattr(printers, "get_console", lambda: console)
    keyword = KeywordResult(
        id="k1", name="Press Element", resolved_name="Press Element (btn)", elapsed="0.10s", status="PASS", reason="",
        lookup_s=lookup_s,
    )
    module = ModuleResult(name="Login", elapsed="0.10s", status="PASS", keywords=[keyword])
    printer = TreeResultPrinter(TerminalWidthProvider())
    printer.start_live()
    printer.print_tree_log(_TestCaseResult(id="t0", name="TC", elapsed="0.10s", status="PASS", modules=[module]))
    printer.stop_live()
    return console.export_text()


def test_a_step_that_looked_shows_its_strategies_beside_its_name(monkeypatch):
    assert "Press Element (btn)  [Text 0.412s, OCR 1.020s]" in _tree(monkeypatch, {"Text": 0.4123, "OCR": 1.02})


def test_a_step_that_looked_for_nothing_shows_no_lookup(monkeypatch):
    out = _tree(monkeypatch, {})
    assert "Press Element (btn)" in out
    assert "s]" not in out


def _controller(keyword_map, session):
    ctrl = LiveController.__new__(LiveController)
    ctrl.keyword_map = keyword_map
    ctrl._action_keyword = None
    ctrl.recorded = []
    ctrl.saved = True
    ctrl._focus = Focus()
    ctrl._elements_loaded = True
    ctrl.session = session
    ctrl.trace = trajectory.Builder()
    return ctrl


@pytest.fixture
def live(driverless_session):
    return lambda keyword_map: _controller(keyword_map, driverless_session(ElementData()))


def test_a_live_step_reports_the_seconds_its_strategies_spent_looking(live):
    def press(element):
        keyword_outcome.timed(TextElementStrategy(), 0.25)
        keyword_outcome.timed(TextElementStrategy(), 0.5)

    result = live({"press_element": press}).run_keyword("press_element btn")

    assert result.status is ActionStatus.PASS
    assert result.lookup_s == {"Text": 0.75}


def test_a_live_step_counts_the_lookups_of_a_fallback_that_failed(live):
    def press(element):
        keyword_outcome.timed(TextElementStrategy(), 3.0)
        if element == "stale":
            raise OpticsError(Code.E0201, message="not found")

    result = live({"press_element": press})._attempt_combos(
        press, [["stale", "fresh"]], "press_element", "press_element", [], 0.0
    )

    assert result.status is ActionStatus.PASS
    assert result.lookup_s == {"Text": 6.0}


def test_a_live_step_that_fails_still_reports_the_seconds_it_looked(live):
    def press(element):
        keyword_outcome.timed(TextElementStrategy(), 2.0)
        raise OpticsError(Code.E0201, message="not found")

    result = live({"press_element": press}).run_keyword("press_element btn")

    assert result.status is ActionStatus.FAIL
    assert result.lookup_s == {"Text": 2.0}


def test_a_live_step_that_looked_for_nothing_has_no_lookup(live):
    assert live({"wait": lambda: None}).run_keyword("wait").lookup_s == {}


def test_the_history_line_shows_the_lookup_after_the_strategy():
    result = ActionResult(raw="press_element btn", strategy="Text", lookup_s={"Text": 0.4123, "OCR": 1.02})
    text = "".join(t for _style, t in live_tui.LiveTUI._render_entry(result))
    assert "[Text]  lookup Text 0.412s, OCR 1.020s" in text
