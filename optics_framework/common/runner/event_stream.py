"""Run progress written as lines, for output that is not an interactive terminal."""
import json
import sys
from datetime import datetime
from enum import Enum
from typing import TextIO

from optics_framework.common import locator_health
from optics_framework.common.events import EntityType, Event, EventStatus, EventSubscriber
from optics_framework.common.keyword_outcome import lookup_text

EVENT_STREAM_SUBSCRIBER_ID = "event_stream_printer"

_LABELS = {
    EntityType.EXECUTION: "run",
    EntityType.TEST_CASE: "test case",
    EntityType.MODULE: "module",
    EntityType.KEYWORD: "keyword",
    EntityType.POPUP: "popup",
}
_DEPTH = {
    EntityType.EXECUTION: 0, EntityType.TEST_CASE: 0, EntityType.MODULE: 1, EntityType.KEYWORD: 2, EntityType.POPUP: 3,
}
_PROBLEMS = (EventStatus.FAIL, EventStatus.ERROR)
_HEALED = "HEALED"
STATUS_WIDTH = max(len(_HEALED), *(len(status.value) for status in EventStatus))


def _popup_fields(event: Event) -> dict:
    return event.args if event.entity_type == EntityType.POPUP and isinstance(event.args, dict) else {}


def _popup_subject(popup: dict) -> str:
    decided_by = popup.get("decided_by")
    return popup.get("rule") or (f"{popup.get('action') or 'no way out'}, decided by {decided_by}" if decided_by else "no rule")


def _on_device(event: Event, case_on_device: bool) -> str:
    """The device of a step's event. A test case can run on several devices, so its line names one only in a pool run."""
    device = event.extra.get("device")
    return f" on {device}" if device and (case_on_device or event.entity_type != EntityType.TEST_CASE) else ""


def _lookups(event: Event) -> dict[str, float]:
    return json.loads(event.extra["lookup_times"]) if event.extra and "lookup_times" in event.extra else {}


class OutputMode(str, Enum):
    """How ``optics execute`` and ``optics dry_run`` show a run's progress."""
    AUTO = "auto"
    TREE = "tree"
    PLAIN = "plain"
    JSONL = "jsonl"
    NONE = "none"


def resolve_output_mode(mode: OutputMode, stream: TextIO | None = None) -> OutputMode:
    """The mode to use: ``auto`` is the tree on an interactive terminal and plain lines otherwise."""
    if mode is not OutputMode.AUTO:
        return mode
    stream = stream or sys.stdout
    isatty = getattr(stream, "isatty", None)
    return OutputMode.TREE if callable(isatty) and isatty() else OutputMode.PLAIN


def output_mode_for(output: OutputMode | None, use_printer: bool) -> OutputMode:
    """The resolved mode: ``output`` when given, else ``use_printer`` picks auto or none."""
    if output is None:
        output = OutputMode.AUTO if use_printer else OutputMode.NONE
    return resolve_output_mode(output)


def prints_lines(mode: OutputMode) -> bool:
    return mode in (OutputMode.PLAIN, OutputMode.JSONL)


class EventStreamPrinter(EventSubscriber):
    """Writes one line per test case, module, keyword and acted-on popup event, flushed as it arrives.

    ``plain`` lines are for people reading a CI log; ``jsonl`` lines are the events
    themselves, for tools. Events reach subscribers already redacted.
    """

    def __init__(self, mode: OutputMode, stream: TextIO | None = None, case_on_device: bool = False):
        if not prints_lines(mode):
            raise ValueError(f"EventStreamPrinter writes plain or jsonl lines, not {mode.value}")
        self.mode = mode
        # In a pool run each test case runs on one device, so its line names it.
        self.case_on_device = case_on_device
        # Bound now: pytest swaps sys.stdout while the pytest runner's cases run.
        self.stream = stream or sys.stdout
        self._run_reported = False
        # By device: a pool run's devices report at once, and each step's reason belongs to its own device.
        self._last_reason: dict[str | None, str | None] = {}

    async def on_event(self, event: Event) -> None:
        if event.entity_type not in _LABELS or _popup_fields(event).get("verdict") == "none":
            return
        if event.entity_type == EntityType.EXECUTION:
            if event.status not in _PROBLEMS or self._run_reported:
                return
            self._run_reported = True
        line = self.format_jsonl(event) if self.mode is OutputMode.JSONL else self.format_plain(event)
        self._write(line)

    @staticmethod
    def format_jsonl(event: Event) -> str:
        return json.dumps(event.model_dump(mode="json"), ensure_ascii=True)

    def format_plain(self, event: Event) -> str:
        clock = datetime.fromtimestamp(event.timestamp).strftime("%H:%M:%S")
        indent = "  " * _DEPTH[event.entity_type]
        healed = event.status is EventStatus.PASS and event.extra.get("healed") == "true"
        status = _HEALED if healed else event.status.value
        popup = _popup_fields(event)
        subject = _popup_subject(popup) if event.entity_type == EntityType.POPUP else event.name
        line = f'{clock} {status:<{STATUS_WIDTH}} {indent}{_LABELS[event.entity_type]} "{subject}"{_on_device(event, self.case_on_device)}'
        if event.entity_type == EntityType.POPUP:
            line += f" {popup.get('verdict')}"
        if event.elapsed is not None and event.status is not EventStatus.RUNNING:
            line += f" ({event.elapsed:.1f}s)"
        if lookups := _lookups(event):
            line += f" lookup {lookup_text(lookups)}"
        if healed and event.extra.get("heal_summary"):
            return line + ": " + event.extra["heal_summary"]
        if event.status is EventStatus.PASS and event.extra.get("warning"):
            return line + ": warning: " + event.extra["warning"]
        if rescues := locator_health.rescues(event.extra):
            return line + ": " + "; ".join(locator_health.describe(rescue) for rescue in rescues)
        if event.status in _PROBLEMS:
            line += self._reason(event)
        return line

    def _reason(self, event: Event) -> str:
        """The failure's message and code; a parent that failed for its step's reason shows only the code."""
        message = " ".join(event.message.split())
        code = f" [{event.code}]" if event.code else ""
        device = event.extra.get("device")
        repeated = event.entity_type != EntityType.KEYWORD and message and message == self._last_reason.get(device)
        if event.entity_type == EntityType.TEST_CASE:
            self._last_reason[device] = None
        elif message:
            self._last_reason[device] = message
        if repeated:
            return code
        return f": {message}{code}" if message else code

    def _write(self, line: str) -> None:
        try:
            self.stream.write(line + "\n")
        except UnicodeEncodeError:
            encoding = getattr(self.stream, "encoding", None) or "ascii"
            self.stream.write(line.encode(encoding, "replace").decode(encoding) + "\n")
        self.stream.flush()
