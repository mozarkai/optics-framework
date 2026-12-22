"""What a pool run shows while its devices run, and what it found when they are done."""
import sys
from datetime import datetime
from typing import Optional, TextIO

from rich import box
from rich.console import Console, Group
from rich.live import Live
from rich.table import Table
from rich.text import Text

from optics_framework.common import locator_health
from optics_framework.common.events import EntityType, Event, EventStatus, EventSubscriber
from optics_framework.common.runner.event_stream import STATUS_WIDTH, EventStreamPrinter, OutputMode
from optics_framework.common.runner.printers import TreeResultPrinter


class PoolView(EventSubscriber):
    """Shows nothing, as ``--output none`` asks."""

    def __enter__(self) -> "PoolView":
        return self

    def __exit__(self, *_: object) -> None:
        return None

    async def on_event(self, event: Event) -> None:
        return None

    def note(self, device: str, message: str, code: Optional[str] = None, status: EventStatus = EventStatus.ERROR) -> None:
        """Record a device-level event (failed start, lost device, or NOT_RUN when idle)."""

    def moved(self, case: str, device: str) -> None:
        """``case`` left ``device`` for another device."""

    def summary(self, lines: list[str]) -> None:
        """What the run found, once every device is done."""


class Lines(PoolView):
    """The lines of ``--output plain`` or ``jsonl``, each test case line naming its device."""

    def __init__(self, mode: OutputMode, stream: Optional[TextIO] = None):
        self.printer = EventStreamPrinter(mode, stream, case_on_device=True)

    async def on_event(self, event: Event) -> None:
        await self.printer.on_event(event)

    def note(self, device: str, message: str, code: Optional[str] = None, status: EventStatus = EventStatus.ERROR) -> None:
        event = Event(entity_type=EntityType.SESSION, entity_id=device, name=device, status=status,
                      message=message, code=code, extra={"device": device})
        if self.printer.mode is OutputMode.JSONL:
            self._write(EventStreamPrinter.format_jsonl(event))
            return
        clock = datetime.fromtimestamp(event.timestamp).strftime("%H:%M:%S")
        self._write(f'{clock} {event.status.value:<{STATUS_WIDTH}} device "{device}": {message}' + (f" [{code}]" if code else ""))

    def summary(self, lines: list[str]) -> None:
        if self.printer.mode is OutputMode.PLAIN:
            for line in lines:
                self._write(line)

    def _write(self, line: str) -> None:
        self.printer.stream.write(line + "\n")
        self.printer.stream.flush()


class Grid(PoolView):
    """One row for each test case and one column for each device, filled in as the devices report."""

    def __init__(self, cases: list[str], devices: list[str], console: Optional[Console] = None):
        self.cases, self.devices = cases, devices
        self.cells: dict[tuple[str, str], Text] = {}
        self.notes: list[Text] = []
        self.console = console or Console(file=sys.stdout)
        self.live = Live(self, console=self.console, refresh_per_second=4)

    def __enter__(self) -> "Grid":
        self.live.start()
        return self

    def __exit__(self, *_: object) -> None:
        self.live.stop()

    def __rich__(self) -> Group:
        table = Table(box=box.SIMPLE_HEAD, show_edge=False, pad_edge=False)
        table.add_column("Test case", overflow="fold")
        for device in self.devices:
            table.add_column(device, no_wrap=True)
        for case in self.cases:
            table.add_row(case, *(self.cells.get((case, device), Text("·", style="grey50")) for device in self.devices))
        done = sum(1 for cell in self.cells.values() if cell.plain.split()[0] not in ("RUNNING", "MOVED"))
        return Group(table, Text(f"{done} done", style="grey50"), *self.notes)

    async def on_event(self, event: Event) -> None:
        device = event.extra.get("device")
        if event.entity_type == EntityType.TEST_CASE and device and event.name in self.cases:
            self.cells[(event.name, device)] = _cell(event)
        elif event.entity_type == EntityType.KEYWORD and device:
            for row in locator_health.rescues(event.extra):
                self.note(device, f"{event.name}: {locator_health.describe(row)}", status=event.status)

    def note(self, device: str, message: str, code: Optional[str] = None, status: EventStatus = EventStatus.ERROR) -> None:
        style = "red" if status is EventStatus.ERROR else "grey50"
        self.notes.append(Text(f"{device}: {message}" + (f" [{code}]" if code else ""), style=style))

    def moved(self, case: str, device: str) -> None:
        self.cells[(case, device)] = Text("MOVED", style="grey50")

    def summary(self, lines: list[str]) -> None:
        for line in lines:
            self.console.print(Text(line))


def _cell(event: Event) -> Text:
    status = "SKIPPED" if event.status is EventStatus.NOT_RUN else event.status.value
    color = TreeResultPrinter.STATUS_COLORS.get(status, "white")
    timed = event.elapsed is not None and event.status is not EventStatus.RUNNING
    return Text(f"{status} {event.elapsed:.1f}s" if timed else status, style=color)
