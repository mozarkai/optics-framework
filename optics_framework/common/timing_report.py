"""timing.json: where the time of a run went, keyword by keyword.

The runner puts each keyword's clock (``common/run_timing.py``) on its PASS or FAIL event as
``extra["timing"]``. ``TimingReport`` collects them and writes ``timing.json`` into the
execution output folder when the session's events end. The report holds keyword, module and
test case names and seconds only: no params and no values.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

from optics_framework.common.config_handler import Config
from optics_framework.common.events import (
    EntityType,
    Event,
    EventStatus,
    EventSubscriber,
    get_event_manager,
)
from optics_framework.common.logging_config import internal_logger, on_shutdown

TIMING_FILE = "timing.json"
REPORT_VERSION = 1
# The name a bucket has in the console line.
_LABELS = {
    "page_source": "page source",
    "driver": "driver",
    "screenshot": "screenshot",
    "ocr": "OCR",
    "image": "image",
    "llm": "LLM",
    "wait": "wait",
    "optics": "optics",
}


def _add(totals: dict[str, dict[str, float]], name: str, spent: dict[str, Any]) -> None:
    into = totals.setdefault(name, {"s": 0.0})
    into["s"] += float(spent.get("s", 0.0))
    if "calls" in spent:
        into["calls"] = into.get("calls", 0) + int(spent["calls"])


def _rounded(totals: dict[str, dict[str, float]]) -> dict[str, dict[str, float]]:
    return {
        name: {**spent, "s": round(spent["s"], 4)} for name, spent in totals.items()
    }


class TimingReport(EventSubscriber):
    """Collects each keyword's timing from its events and writes them as one report."""

    def __init__(self, output_path: Path) -> None:
        self.output_path = output_path
        self._lock = threading.Lock()
        self._names: dict[str, tuple[str, str | None]] = {}
        self._keywords: list[dict[str, Any]] = []

    async def on_event(self, event: Event) -> None:
        if event.entity_type in (EntityType.TEST_CASE, EntityType.MODULE):
            with self._lock:
                self._names[event.entity_id] = (event.name, event.parent_id)
            return
        timing = (event.extra or {}).get("timing")
        if event.entity_type != EntityType.KEYWORD or not timing:
            return
        if event.status not in (EventStatus.PASS, EventStatus.FAIL):
            return
        try:
            spent = json.loads(timing)
        except ValueError:
            internal_logger.debug(
                "Skipping a keyword timing that is not JSON: %r", timing
            )
            return
        with self._lock:
            self._keywords.append({"event": event, "timing": spent})

    def report(self) -> dict[str, Any] | None:
        """The report, or None when no keyword sent its timing."""
        with self._lock:
            keywords, names = list(self._keywords), dict(self._names)
        if not keywords:
            return None
        buckets: dict[str, dict[str, float]] = {}
        commands: dict[str, dict[str, float]] = {}
        rows = []
        for kept in keywords:
            event, spent = kept["event"], kept["timing"]
            module, case_id = names.get(event.parent_id or "", (None, None))
            case = names.get(case_id or "", (None, None))[0]
            for name, part in spent.get("buckets", {}).items():
                _add(buckets, name, part)
            for name, part in spent.get("driver_commands", {}).items():
                _add(commands, name, part)
            rows.append(
                {
                    "test_case": case,
                    "module": module,
                    "keyword": event.name,
                    "status": event.status.value,
                    **spent,
                }
            )
        total = sum(float(row.get("total_s", 0.0)) for row in rows)
        return {
            "version": REPORT_VERSION,
            "total_s": round(total, 4),
            "buckets": _rounded(buckets),
            "driver_commands": dict(
                sorted(_rounded(commands).items(), key=lambda item: -item[1]["s"])
            ),
            "keywords": rows,
        }

    def close(self) -> None:
        report = self.report()
        if report is None:
            return
        try:
            self.output_path.parent.mkdir(parents=True, exist_ok=True)
            self.output_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
        except OSError as e:
            internal_logger.warning("Could not write %s: %s", self.output_path, e)
            return
        internal_logger.debug("Wrote the timing report to %s", self.output_path)


def summary_line(path: Path) -> str | None:
    """One line that says where the time of the run in ``path`` went, or None without a report."""
    try:
        report = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    total = float(report.get("total_s") or 0.0)
    if total <= 0:
        return None
    parts = [
        (spent["s"] / total, _LABELS.get(name, name))
        for name, spent in report.get("buckets", {}).items()
        if spent.get("s", 0.0) > 0
    ]
    shares = ", ".join(
        f"{label} {share:.0%}"
        for share, label in sorted(parts, reverse=True)
        if share >= 0.005
    )
    return f"Time in keywords {total:.1f} s: {shares} (details: {path})"


class _Reports:
    """The timing report of each session, written when the session ends or the process exits."""

    def __init__(self) -> None:
        self._reports: dict[str, TimingReport] = {}
        self._lock = threading.Lock()

    def setup(self, session_id: str, config: Config) -> None:
        if (
            not getattr(config, "timing_report", True)
            or not config.execution_output_path
        ):
            return
        with self._lock:
            old = self._reports.pop(session_id, None)
            if old is not None:
                old.close()
            folder = Path(config.execution_output_path)
            path = folder / TIMING_FILE
            if any(report.output_path == path for report in self._reports.values()):
                path = folder / f"timing_{session_id}.json"
            # A report from an earlier run would read as this run's when this run writes none.
            try:
                path.unlink(missing_ok=True)
            except OSError as e:
                internal_logger.debug("Could not remove the earlier %s: %s", path, e)
            report = TimingReport(path)
            get_event_manager(session_id).subscribe("timing", report)
            self._reports[session_id] = report

    def cleanup(self, session_id: str) -> None:
        with self._lock:
            report = self._reports.pop(session_id, None)
        if report is not None:
            report.close()

    def close_all(self) -> None:
        with self._lock:
            reports = list(self._reports.values())
        for report in reports:
            report.close()


_registry = _Reports()
on_shutdown(_registry.close_all)


def setup_timing_report(session_id: str, config: Config) -> None:
    """Write ``timing.json`` for the session, unless ``timing_report`` is off or there is no output folder."""
    _registry.setup(session_id, config)


def cleanup_timing_report(session_id: str) -> None:
    """Write the session's report and forget it."""
    _registry.cleanup(session_id)
