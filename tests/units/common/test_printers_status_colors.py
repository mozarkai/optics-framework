"""The colour the live tree gives a row's status cell, for every status a run can produce."""
from rich.text import Text

from optics_framework.common.events import EventStatus
from optics_framework.common.runner.printers import TerminalWidthProvider, TreeResultPrinter

# printers.create_label uses this when a status has no entry in STATUS_COLORS.
FALLBACK = "white"


class _FixedWidth(TerminalWidthProvider):
    def get_terminal_width(self, default: int = 80) -> int:
        return 120


def _status_style(status: str) -> str:
    """The style of the status cell of one tree row, read off the rendered row."""
    row: Text = TreeResultPrinter(_FixedWidth()).create_label("Press Element", "0.00s", status, 2)
    cells = [span for span in row.spans if row.plain[span.start:span.end].strip() == status]
    assert len(cells) == 1, f"expected one {status} cell in {row.plain!r}, found {len(cells)}"
    return str(cells[0].style)


def test_a_pending_row_is_dim_and_a_finished_row_is_not():
    pending = _status_style(EventStatus.NOT_RUN.value)
    finished = _status_style(EventStatus.PASS.value)
    assert pending == "grey50", f"a pending row is drawn {pending}, not the dim colour STATUS_COLORS names"
    assert finished == "green"
    assert pending != finished


def test_no_status_a_run_produces_falls_back_to_the_fallback_colour():
    fell_back = [status.value for status in EventStatus if _status_style(status.value) == FALLBACK]
    assert not fell_back, f"STATUS_COLORS has no entry for {fell_back}, so the tree draws them {FALLBACK}"
