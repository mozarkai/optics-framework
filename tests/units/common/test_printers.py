import io
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import pytest
from rich.console import Console
from rich.live import Live

from optics_framework.common.logging_config import use_secrets
from optics_framework.common.runner import printers
from optics_framework.common.runner.printers import (
    KeywordResult,
    ModuleResult,
    TerminalWidthProvider,
    TestCaseResult as CaseResult,
    TreeResultPrinter,
)


class AdjustableWidth(TerminalWidthProvider):
    width = 60

    def get_terminal_width(self, default: int = 80) -> int:
        return self.width


@pytest.fixture
def manual_tree(monkeypatch):
    monkeypatch.setenv("TERM", "xterm")
    console = Console(record=True, width=160, file=io.StringIO(), force_terminal=True, force_interactive=True,
                      legacy_windows=False)
    monkeypatch.setattr(printers, "get_console", lambda: console)
    lives = []

    # Drive the same refresh a terminal receives without racing the background timer.
    def controlled_live(*args, **kwargs):
        live = Live(*args, auto_refresh=False, **kwargs)
        lives.append(live)
        return live

    monkeypatch.setattr(printers, "Live", controlled_live)
    width = AdjustableWidth()
    printer = TreeResultPrinter(width)

    def refresh():
        lives[0].refresh()
        return console.export_text()

    try:
        yield printer, width, refresh, console
    finally:
        printer.stop_live()


@pytest.fixture
def checkout_case():
    step = KeywordResult(
        id="step", name="Press Element", resolved_name="Press Element", elapsed="0.00s", status="NOT_RUN", reason="",
    )
    module = ModuleResult(id="module", name="Checkout", device="phone", elapsed="0.00s", status="NOT_RUN", keywords=[step])
    case = CaseResult(id="case", name="Buy a ticket", elapsed="0.00s", status="NOT_RUN", modules=[module])
    return case, module, step


def test_refresh_formats_only_the_latest_rows_and_reflows_after_resize(manual_tree, checkout_case):
    printer, width, refresh, _ = manual_tree
    case, module, step = checkout_case
    printer.test_state = {case.name: case}
    printer.start_run(1)
    with patch.object(printer, "create_label", wraps=printer.create_label) as format_label:
        printer.start_live()
        format_label.reset_mock()
        for status in ("RUNNING", "RETRYING", "RUNNING"):
            step.status = status
            printer.print_tree_log(case, step)
        assert format_label.call_count == 0

        module.status = "RUNNING"
        step.resolved_name = "Press the very long confirmation button label"
        printer.print_tree_log(case, module)
        assert format_label.call_count == 0

        narrow = refresh()
        assert "Press the very long" in narrow
        assert step.resolved_name not in narrow
        assert "Press Element" not in narrow
        assert "RETRYING" not in narrow
        assert format_label.call_count == 3

        refresh()
        assert format_label.call_count == 3

        width.width = 160
        wide = refresh()
        assert step.resolved_name in wide
        assert format_label.call_count == 6


def test_tree_masks_with_the_published_scope_and_again_on_stop(manual_tree, checkout_case):
    printer, width, refresh, console = manual_tree
    case, module, step = checkout_case
    marker = "fake-session-value-12345"
    late_marker = "fake-later-value-67890"
    width.width = 160
    printer.test_state = {case.name: case}
    printer.start_run(1)
    use_secrets({marker})
    try:
        printer.start_live()
        step.status = module.status = case.status = "FAIL"
        step.reason = f"Target not found: {marker} / {late_marker}"
        step.hint = "Open the confirmation screen first."
        printer.print_tree_log(case, step)
        printer.print_tree_log(case, module)
        printer.print_tree_log(case, case)
        printer.print_tree_log(CaseResult(id="skip", name="Skipped case", elapsed="0.00s", status="SKIPPED"))

        with ThreadPoolExecutor(max_workers=1) as worker:
            background_output = worker.submit(refresh).result(timeout=10)
        assert "Target not found: ****" in background_output
        assert marker not in background_output

        # No result update follows this registration. Stop must paint with the latest scope.
        use_secrets({marker, late_marker})
        printer.stop_live()
    finally:
        use_secrets(set())

    output = console.export_text()
    assert "Buy a ticket › Checkout on phone › Press Element" in output
    assert "Total Test Cases: 2 | Passed: 0 | Failed: 1 | Skipped: 1" in output
    assert "Target not found: **** / ****" in output
    assert "Open the confirmation screen first." in output
    assert marker not in output
    assert late_marker not in output


def test_tree_lists_what_a_dry_run_warns_of_on_a_step_that_passed(manual_tree, checkout_case):
    printer, width, refresh, _ = manual_tree
    case, module, step = checkout_case
    width.width = 160
    printer.test_state = {case.name: case}
    printer.start_run(1)
    printer.start_live()
    step.status = module.status = case.status = "PASS"
    step.warning = "Module 'Missing' not found in modules. A run that takes this branch fails with E0601."
    printer.print_tree_log(case, step)

    output = refresh()
    assert "Warnings" in output
    assert "Buy a ticket › Checkout on phone › Press Element" in output
    assert step.warning in output
    assert "Failures" not in output


@pytest.mark.parametrize(("columns", "shown"), [
    (80, "...  [Text 0.412s, OCR 1.020s, Image 0.123s] | "),
    (77, "  [Text 0.412s, OCR 1.020s, Image 0.123s] | "),
    (60, "Press Element (//andr... | "),  # the timings are wider than the name column
])
def test_a_narrow_tree_cuts_the_name_before_the_lookup_times(manual_tree, checkout_case, columns, shown):
    printer, width, refresh, _ = manual_tree
    case, _, step = checkout_case
    step.resolved_name = "Press Element (//android.widget.Button[@content-desc='Confirm and pay'])"
    step.lookup_s = {"Text": 0.412, "OCR": 1.02, "Image": 0.123}
    width.width = columns
    printer.test_state = {case.name: case}
    printer.start_run(1)
    printer.start_live()

    rows = refresh().splitlines()

    assert any(shown in row and "NOT_RUN" in row for row in rows), rows
