"""Run-level phase, strategy, and step timing instrumentation and reporting."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from enum import StrEnum
import json
from pathlib import Path
import threading
import time
from typing import Any

TIME_REPORT_FILENAME = "time_report.json"
_SLOWEST_LIMIT = 10


class TimingPhase(StrEnum):
    """Canonical phase buckets reported in ``time_report.json`` and log summaries."""

    SETUP = "setup"
    CAPTURE = "capture"
    LOCATE = "locate"
    DRIVER_ACT = "driver_act"
    CAPTURE_SAVE = "capture_save"
    POPUP_GUARD = "popup_guard"
    WAIT = "wait"
    SELF_HEAL = "self_heal"
    REPORT_FLUSH = "report_flush"


@dataclass
class _PhaseBucket:
    total_s: float = 0.0
    count: int = 0


@dataclass
class _StrategyBucket:
    attempts: int = 0
    hits: int = 0
    misses: int = 0
    total_s: float = 0.0


@dataclass
class _StepRecord:
    name: str
    status: str
    total_s: float
    phases: dict[str, float]


@dataclass
class _StackFrame:
    phase: str
    started_at: float
    child_s: float = 0.0


class RunTimer:
    """Thread-safe exclusive phase, strategy, and per-step timing accumulator for one session."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._local = threading.local()
        self.wall_start: float = time.perf_counter()
        self._phases: dict[str, _PhaseBucket] = {}
        self._strategies: dict[str, _StrategyBucket] = {}
        self._steps: list[_StepRecord] = []

    def _stack(self) -> list[_StackFrame]:
        stack = getattr(self._local, "stack", None)
        if stack is None:
            stack = []
            self._local.stack = stack
        return stack

    def set_wall_start(self, started_at: float) -> None:
        """Anchor ``wall_start`` to an earlier timestamp (such as pre-session setup)."""
        with self._lock:
            self.wall_start = min(self.wall_start, started_at)

    def _add_phase(self, phase: str, elapsed_s: float, count: int = 1) -> None:
        if elapsed_s < 0:
            return
        with self._lock:
            bucket = self._phases.get(phase)
            if bucket is None:
                bucket = _PhaseBucket()
                self._phases[phase] = bucket
            bucket.total_s += elapsed_s
            bucket.count += count

    def record_phase(self, phase: str, elapsed_s: float, count: int = 1) -> None:
        """Add ``elapsed_s`` to ``phase`` directly, excluding it from any enclosing phase."""
        if elapsed_s < 0:
            return
        self._add_phase(phase, elapsed_s, count)
        stack = self._stack()
        if stack:
            stack[-1].child_s += elapsed_s

    @contextmanager
    def phase(self, name: str) -> Iterator[None]:
        """Measure exclusive time spent inside ``name`` without double-counting nested phases."""
        stack = self._stack()
        frame = _StackFrame(name, time.perf_counter())
        stack.append(frame)
        try:
            yield
        finally:
            ended = time.perf_counter()
            stack.pop()
            total = max(0.0, ended - frame.started_at)
            exclusive = max(0.0, total - frame.child_s)
            self._add_phase(name, exclusive)
            if stack:
                stack[-1].child_s += total

    def record_strategy(self, strategy_name: str, hit: bool, elapsed_s: float) -> None:
        """Record one locator or screenshot strategy attempt."""
        elapsed = max(0.0, elapsed_s)
        with self._lock:
            bucket = self._strategies.get(strategy_name)
            if bucket is None:
                bucket = _StrategyBucket()
                self._strategies[strategy_name] = bucket
            bucket.attempts += 1
            if hit:
                bucket.hits += 1
            else:
                bucket.misses += 1
            bucket.total_s += elapsed

    def snapshot_phases(self) -> dict[str, float]:
        """Current total seconds per phase, used to compute per-step deltas."""
        with self._lock:
            return {name: bucket.total_s for name, bucket in self._phases.items()}

    def record_step(
        self, name: str, status: str, total_s: float, before_snapshot: dict[str, float]
    ) -> None:
        """Record a completed keyword step with its exclusive phase deltas."""
        after = self.snapshot_phases()
        deltas: dict[str, float] = {}
        for phase_name, value in after.items():
            delta = value - before_snapshot.get(phase_name, 0.0)
            if delta >= 0.0005:
                deltas[phase_name] = round(delta, 4)
        with self._lock:
            self._steps.append(
                _StepRecord(
                    name=name, status=status, total_s=max(0.0, total_s), phases=deltas
                )
            )

    def summary_dict(self) -> dict[str, Any]:
        """Structured timing breakdown suitable for JSON output."""
        wall_s = max(0.0, time.perf_counter() - self.wall_start)
        with self._lock:
            phases_copy = {k: (v.total_s, v.count) for k, v in self._phases.items()}
            strategies_copy = {
                k: (v.attempts, v.hits, v.misses, v.total_s)
                for k, v in self._strategies.items()
            }
            top_steps = sorted(self._steps, key=lambda s: s.total_s, reverse=True)[
                :_SLOWEST_LIMIT
            ]

        tracked_s = sum(total for total, _ in phases_copy.values())
        denom = wall_s if wall_s > 0 else tracked_s
        phases_out = {
            name: {
                "total_s": round(total, 4),
                "pct": round((total / denom) * 100.0, 1) if denom > 0 else 0.0,
                "count": count,
            }
            for name, (total, count) in sorted(
                phases_copy.items(), key=lambda kv: kv[1][0], reverse=True
            )
        }
        strategies_out = {
            name: {
                "attempts": attempts,
                "hits": hits,
                "misses": misses,
                "total_s": round(total, 4),
            }
            for name, (attempts, hits, misses, total) in sorted(
                strategies_copy.items(), key=lambda kv: kv[1][3], reverse=True
            )
        }
        slowest = [
            {
                "name": step.name,
                "status": step.status,
                "total_s": round(step.total_s, 4),
                "phases": step.phases,
            }
            for step in top_steps
        ]
        return {
            "total_wall_s": round(wall_s, 4),
            "tracked_s": round(tracked_s, 4),
            "untracked_s": round(max(0.0, wall_s - tracked_s), 4),
            "phases": phases_out,
            "strategies": strategies_out,
            "slowest_steps": slowest,
        }

    def summary_lines(self) -> list[str]:
        """Concise human-readable timing lines for execution logs."""
        summary = self.summary_dict()
        lines = [f"Run timing: total={summary['total_wall_s']:.2f}s"]
        if summary["phases"]:
            parts = [
                f"{name}={info['total_s']:.2f}s ({info['pct']:.0f}%)"
                for name, info in summary["phases"].items()
            ]
            lines.append("Timing phases: " + ", ".join(parts))
        if summary["strategies"]:
            parts = [
                f"{name}: {info['attempts']}x ({info['hits']} hit, {info['total_s']:.2f}s)"
                for name, info in summary["strategies"].items()
            ]
            lines.append("Timing strategies: " + ", ".join(parts))
        if summary["slowest_steps"]:
            parts = [
                f"{s['name']} ({s['total_s']:.2f}s)"
                for s in summary["slowest_steps"][:5]
            ]
            lines.append("Slowest steps: " + ", ".join(parts))
        return lines

    def write_report(self, output_dir: str | Path) -> Path:
        """Write ``time_report.json`` into ``output_dir`` and return its path."""
        target_dir = Path(output_dir)
        target_dir.mkdir(parents=True, exist_ok=True)
        report_path = target_dir / TIME_REPORT_FILENAME
        report_path.write_text(
            json.dumps(self.summary_dict(), indent=2), encoding="utf-8"
        )
        return report_path


_current_timer: ContextVar[RunTimer | None] = ContextVar(
    "optics_run_timer", default=None
)
_registry_lock = threading.Lock()
_timers: dict[str, RunTimer] = {}


def get_run_timer(session_id: str) -> RunTimer:
    """Return the ``RunTimer`` for ``session_id``, creating one on first access."""
    with _registry_lock:
        timer = _timers.get(session_id)
        if timer is None:
            timer = RunTimer()
            _timers[session_id] = timer
        return timer


def peek_run_timer(session_id: str) -> RunTimer | None:
    """Return the ``RunTimer`` for ``session_id`` if one exists, else None."""
    with _registry_lock:
        return _timers.get(session_id)


def remove_run_timer(session_id: str) -> None:
    """Discard the ``RunTimer`` registered for ``session_id``."""
    with _registry_lock:
        _timers.pop(session_id, None)


def active_timer() -> RunTimer | None:
    """Return the ``RunTimer`` bound to the current execution context, if any."""
    return _current_timer.get()


@contextmanager
def bind_run_timer(timer: RunTimer) -> Iterator[RunTimer]:
    """Bind ``timer`` to the current context for the duration of the block."""
    token = _current_timer.set(timer)
    try:
        yield timer
    finally:
        _current_timer.reset(token)


def timed_phase(name: str) -> AbstractContextManager[None]:
    """Time ``name`` on the active ``RunTimer``, or act as a no-op when unbound."""
    timer = _current_timer.get()
    return timer.phase(name) if timer is not None else nullcontext()


def record_phase(name: str, elapsed_s: float, count: int = 1) -> None:
    """Record ``elapsed_s`` for ``name`` on the active ``RunTimer``, if bound."""
    timer = _current_timer.get()
    if timer is not None:
        timer.record_phase(name, elapsed_s, count=count)


def record_strategy(strategy_name: str, hit: bool, elapsed_s: float) -> None:
    """Record a strategy attempt on the active ``RunTimer``, if bound."""
    timer = _current_timer.get()
    if timer is not None:
        timer.record_strategy(strategy_name, hit, elapsed_s)
