import io
from threading import Thread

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


class RecordingWidth(TerminalWidthProvider):
    def __init__(self) -> None:
        self.width = 60
        self.reads = 0

    def get_terminal_width(self, default: int = 80) -> int:
        self.reads += 1
        return self.width


def test_a_burst_of_status_updates_only_formats_the_latest_tree(monkeypatch):
    monkeypatch.setenv("TERM", "xterm")
    console = Console(record=True, width=160, file=io.StringIO(), force_terminal=True, force_interactive=True,
                      legacy_windows=False)
    monkeypatch.setattr(printers, "get_console", lambda: console)
    lives = []
    # Drive the final refresh deterministically, without a timer racing the burst.
    def controlled_live(*args, **kwargs):
        live = Live(*args, auto_refresh=False, **kwargs)
        lives.append(live)
        return live

    monkeypatch.setattr(printers, "Live", controlled_live)
    width = RecordingWidth()
    printer = TreeResultPrinter(width)
    marker = "fake-session-value-12345"
    step = KeywordResult(
        id="step", name="Press Element", resolved_name="Press Element", elapsed="0.00s", status="NOT_RUN", reason="",
    )
    module = ModuleResult(id="module", name="Checkout", device="phone", elapsed="0.00s", status="NOT_RUN", keywords=[step])
    case = CaseResult(id="case", name="Buy a ticket", elapsed="0.00s", status="NOT_RUN", modules=[module])
    printer.test_state = {case.name: case}
    printer.start_run(1)
    printer.start_live()
    width_reads_before_burst = width.reads
    use_secrets({marker})
    try:
        for status in ("RUNNING", "RETRYING", "RUNNING"):
            step.status = status
            printer.print_tree_log(case)

        assert width.reads == width_reads_before_burst

        module.status = "RUNNING"
        step.resolved_name = "Press the very long confirmation button label"
        printer.print_tree_log(case, module)
        step.status = module.status = case.status = "FAIL"
        step.reason = f"Target not found: {marker}"
        step.hint = "Open the confirmation screen first."
        printer.print_tree_log(case, step)
        printer.print_tree_log(case, module)
        printer.print_tree_log(case, case)
        assert width.reads == width_reads_before_burst
        width.width = 160

        refresh = Thread(target=lives[0].refresh)
        refresh.start()
        refresh.join(timeout=10)
        assert not refresh.is_alive()
        background_output = console.export_text(clear=True)
        assert "Target not found: ****" in background_output
        assert marker not in background_output

        printer.print_tree_log(CaseResult(id="skip", name="Skipped case", elapsed="0.00s", status="SKIPPED"))
    finally:
        printer.stop_live()
        use_secrets(set())

    output = console.export_text()
    assert "Buy a ticket › Checkout on phone › Press the very long confirmation button label" in output
    assert any("Press the very long confirmation button label" in line and " | " in line for line in output.splitlines())
    assert "Total Test Cases: 2 | Passed: 0 | Failed: 1 | Skipped: 1" in output
    assert "Target not found: ****" in output
    assert "Open the confirmation screen first." in output
    assert marker not in output
