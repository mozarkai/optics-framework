"""TreeResultPrinter's Failures panel, rendered to a recorded console."""
import io
from types import SimpleNamespace

from rich.console import Console

from optics_framework.common.runner import printers
from optics_framework.common.runner.printers import (
    KeywordResult,
    ModuleResult,
    TerminalWidthProvider,
    TreeResultPrinter,
)
# Aliased so pytest does not collect it.
from optics_framework.common.runner.printers import TestCaseResult as _TestCaseResult


class TestFailuresPanel:
    @staticmethod
    def _rendered(monkeypatch, test_state, width=200):
        console = Console(record=True, width=width, file=io.StringIO())
        monkeypatch.setattr(printers, "get_console", lambda: console)
        printer = TreeResultPrinter(TerminalWidthProvider())
        printer.start_live()
        for result in test_state.values():
            printer.print_tree_log(result)
        printer.stop_live()
        return console.export_text()

    def test_shows_where_each_step_failed_with_its_reason_and_hint(self, monkeypatch):
        keyword = KeywordResult(
            id="k1", name="Press Element", resolved_name="Press Element (btn)", elapsed="0.10s", status="FAIL",
            reason="login_button is not on the screen.", hint="Check that the app shows the screen you expect.",
        )
        module = ModuleResult(name="Login", elapsed="0.10s", status="FAIL", keywords=[keyword])
        passing = ModuleResult(name="Launch App", elapsed="0.10s", status="PASS")
        out = self._rendered(monkeypatch, {
            "TC OK": _TestCaseResult(id="t0", name="TC OK", elapsed="0.10s", status="PASS", modules=[passing]),
            "TC Broken": _TestCaseResult(id="t1", name="TC Broken", elapsed="0.20s", status="FAIL", modules=[module]),
        })

        assert "Failures" in out
        assert "TC Broken › Login › Press Element (btn)" in out
        assert "login_button is not on the screen." in out
        assert "Check that the app shows the screen you expect." in out
        assert "TC OK ›" not in out

    def test_a_passing_run_has_no_failures_panel(self, monkeypatch):
        passing = ModuleResult(name="Launch App", elapsed="0.10s", status="PASS")
        out = self._rendered(monkeypatch, {"TC OK": _TestCaseResult(id="t0", name="TC OK", elapsed="0.10s", status="PASS", modules=[passing])})
        assert "Failures" not in out


class TestLookupTimes:
    @staticmethod
    def _tree(monkeypatch, lookup_s):
        monkeypatch.setenv("COLUMNS", "200")
        keyword = KeywordResult(
            id="k1", name="Press Element", resolved_name="Press Element (btn)", elapsed="0.10s", status="PASS", reason="",
            lookup_s=lookup_s,
        )
        module = ModuleResult(name="Login", elapsed="0.10s", status="PASS", keywords=[keyword])
        case = _TestCaseResult(id="t0", name="TC", elapsed="0.10s", status="PASS", modules=[module])
        return TestFailuresPanel._rendered(monkeypatch, {"TC": case})

    def test_a_step_that_looked_shows_its_strategies_beside_its_name(self, monkeypatch):
        assert "Press Element (btn)  [Text 0.412s, OCR 1.020s]" in self._tree(monkeypatch, {"Text": 0.4123, "OCR": 1.02})

    def test_a_step_that_looked_for_nothing_shows_no_lookup(self, monkeypatch):
        out = self._tree(monkeypatch, {})
        assert "Press Element (btn)" in out
        assert "s]" not in out

    def test_a_long_step_name_is_cut_before_its_lookups(self, monkeypatch):
        monkeypatch.setenv("COLUMNS", "80")
        keyword = KeywordResult(
            id="k1", name="Press Element", resolved_name="Press Element (" + "x" * 80 + ")", elapsed="0.10s",
            status="PASS", reason="", lookup_s={"Text": 0.4123},
        )
        module = ModuleResult(name="Login", elapsed="0.10s", status="PASS", keywords=[keyword])
        case = _TestCaseResult(id="t0", name="TC", elapsed="0.10s", status="PASS", modules=[module])
        out = TestFailuresPanel._rendered(monkeypatch, {"TC": case}, width=80)
        assert "...  [Text 0.412s]" in out


def test_a_row_on_a_narrow_terminal_keeps_its_name_part_within_the_name_width():
    printer = TreeResultPrinter(SimpleNamespace(get_terminal_width=lambda: 40))
    name_width = 40 - 26 - 2
    label = printer.create_label("Press Element", "0.10s", "PASS", 0, suffix=" [Text 0.41s, XPath 1.20s]")
    assert len(label.plain.split(" | ")[0]) <= name_width
