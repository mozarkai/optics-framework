"""Multi-device suite runner: process pool, dynamic test split queue, live display and JUnit merger."""
from __future__ import annotations

import collections
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from difflib import get_close_matches
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import signal
import subprocess  # nosec B404 - fixed python -m optics_framework.helper.cli invocation, never a shell
import sys
import tempfile
import threading
import time
from typing import Any, Optional
import xml.etree.ElementTree as ET  # nosec B405

from rich.console import Console
from rich.live import Live
from rich.table import Table
from rich.text import Text

from optics_framework.common.config_handler import Config
from optics_framework.common.error import Code, OpticsError, plain
from optics_framework.common.events import EntityType, Event, EventStatus
from optics_framework.common.logging_config import internal_logger, mask_secrets as redact
from optics_framework.common.models import CaseKind, TestCaseNode
from optics_framework.common.runner.event_stream import EventStreamPrinter, OutputMode, output_mode_for

ENV_DEVICE_OUTPUT_DIR = "OPTICS_DEVICE_OUTPUT_DIR"  # nosec B105 - env var name, not a secret
ENV_SPLIT_URL = "OPTICS_SPLIT_URL"  # nosec B105 - env var name, not a secret
ENV_SPLIT_GRANT_FILE = "OPTICS_SPLIT_GRANT_FILE"  # nosec B105 - env var name, not a secret

_JUNIT_FILENAME = "junit_output.xml"
_STOP_SIGNALS = (signal.SIGINT, signal.SIGTERM)
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_BOX_BORDER_CHARS = "╭╮╰╯─│┌┐└┘├┤┬┴┼═║╔╗╚╝"
_STATUS_STYLES = {
    "QUEUED": "dim",
    "RUNNING": "cyan",
    "PASS": "green",  # nosec B105 - Rich display style for passing status, not a credential
    "FAIL": "red",
    "ERROR": "bold red",
    "STOPPED": "yellow",
}


@dataclass(frozen=True)
class TargetDevices:
    """Validated multi-device execution plan."""

    targets: list[str]
    split: bool
    jobs: int


@dataclass
class DeviceProgress:
    """Live counters and outcome for one child device worker."""

    device: str
    status: str = "QUEUED"
    passed: int = 0
    failed: int = 0
    errors: int = 0
    skipped: int = 0
    current_test: str = ""
    last_issue: str = ""
    started_at: Optional[float] = None
    elapsed: float = 0.0
    exit_code: Optional[int] = None
    stderr_lines: list[str] = field(default_factory=list)


def output_root(config: Optional[Config], folder_path: str) -> Path:
    """Top-level directory holding per-device subdirs and merged ``junit_output.xml``."""
    if config is not None and config.execution_output_path:
        return Path(config.execution_output_path).resolve()
    return (Path(folder_path) / "execution_output").resolve()


def has_enabled_driver(config: Optional[Config]) -> bool:
    """True when top-level ``driver_sources`` has at least one enabled driver."""
    if config is None:
        return False
    return any(
        dep.enabled
        for entry in config.driver_sources
        for dep in entry.values()
    )


def validate_single_device(config: Optional[Config], device: str) -> None:
    """Verify ``device`` exists in ``config.devices`` cleanly before opening a session."""
    devices = dict(config.devices) if config is not None else {}
    if not devices:
        raise OpticsError(
            Code.E0501,
            message="config.yaml must define a devices: section when using --device.",
        )
    if device not in devices:
        raise OpticsError(Code.E0501, message=_unknown_device_message([device], devices))


def resolve_target_devices(
    config: Optional[Config],
    *,
    device: Optional[str] = None,
    each_device: Optional[list[str]] = None,
    split: Optional[list[str]] = None,
    jobs: Optional[int] = None,
) -> Optional[TargetDevices]:
    """Validate and resolve multi-device targets; returns None for single-session execution."""
    selected_modes = sum(opt is not None for opt in (device, each_device, split))
    if selected_modes > 1:
        raise OpticsError(Code.E0501, message="Use only one of --device, --each-device, or --split.")
    if jobs is not None and jobs < 1:
        raise OpticsError(Code.E0501, message="--jobs must be at least 1.")

    devices = dict(config.devices) if config is not None else {}
    if selected_modes == 0:
        if devices and not has_enabled_driver(config):
            available = ", ".join(devices)
            raise OpticsError(
                Code.E0501,
                message=(
                    f"config.yaml defines devices ({available}) with no top-level driver. "
                    "Pass --device <id>, --each-device, or --split."
                ),
            )
        return None

    if device is not None:
        validate_single_device(config, device)
        return None

    if not devices:
        raise OpticsError(
            Code.E0501,
            message="config.yaml must define a non-empty devices: section for --each-device or --split.",
        )

    raw_targets = each_device if each_device is not None else split
    targets = _validate_device_list(raw_targets or [], devices)
    return TargetDevices(targets=targets, split=split is not None, jobs=jobs or len(targets))


def _validate_device_list(requested: list[str], available: dict[str, Any]) -> list[str]:
    if not requested:
        return list(available.keys())
    unknown = [dev for dev in requested if dev not in available]
    if unknown:
        raise OpticsError(Code.E0501, message=_unknown_device_message(unknown, available))
    seen: set[str] = set()
    for dev in requested:
        if dev in seen:
            raise OpticsError(Code.E0501, message=f"Duplicate device {dev!r} in device list.")
        seen.add(dev)
    return list(requested)


def _unknown_device_message(unknown: list[str], available: dict[str, Any]) -> str:
    options = list(available.keys())
    hints = []
    for dev in unknown:
        close = get_close_matches(dev, options, n=1, cutoff=0.5)
        hints.append(f"{dev!r} (did you mean {close[0]!r}?)" if close else repr(dev))
    return f"Unknown device(s): {', '.join(hints)}. Configured: {', '.join(options) or 'none'}."


def regular_case_names(execution_queue: Optional[TestCaseNode]) -> list[str]:
    """Names of selectable ``TEST`` cases in execution order."""
    names: list[str] = []
    node = execution_queue
    while node is not None:
        if node.kind is CaseKind.TEST:
            names.append(node.name)
        node = node.next
    return names


def split_test_slices(test_names: list[str], devices: list[str]) -> list[tuple[str, list[str]]]:
    """Static round-robin distribution used for dry-run and pytest splits."""
    if not devices or not test_names:
        return []
    count = len(devices)
    slices: list[tuple[str, list[str]]] = []
    for idx, dev in enumerate(devices):
        part = test_names[idx::count]
        if part:
            slices.append((dev, part))
    return slices


def _make_split_handler(server: "SplitQueueServer") -> type[BaseHTTPRequestHandler]:
    class _SplitHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802 - stdlib BaseHTTPRequestHandler dispatch
            if self.path != "/claim":
                self._send_json(404, {"error": "not found"})
                return
            if not server.authorized(self.headers.get("Authorization", "")):
                self._send_json(401, {"error": "unauthorized"})
                return
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(min(max(length, 0), 65536)) if length else b"{}"
            try:
                body = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                body = {}
            device = str(body.get("device") or "")
            claim_id = str(body.get("claim_id") or "")
            self._send_json(200, {"test_case": server.claim(device, claim_id)})

        def _send_json(self, code: int, payload: dict[str, Any]) -> None:
            data = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, _fmt: str, *_args: object) -> None:
            return

    return _SplitHandler


class SplitQueueServer:
    """Thread-safe local HTTP work-stealing queue for dynamic ``--split`` execution."""

    def __init__(self, test_names: list[str]) -> None:
        self._queue: collections.deque[str] = collections.deque(test_names)
        self._claimed: dict[str, list[str]] = {}
        self._issued: dict[tuple[str, str], Optional[str]] = {}
        self._lock = threading.Lock()
        self.grant = secrets.token_urlsafe(24)
        self.grant_file: Optional[Path] = None
        self._httpd: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    @property
    def url(self) -> str:
        if self._httpd is None:
            raise RuntimeError("SplitQueueServer is not running")
        host, port = self._httpd.server_address[:2]
        return f"http://{host}:{port}"  # NOSONAR loopback queue binds 127.0.0.1 with bearer auth

    def authorized(self, header: str) -> bool:
        prefix = "Bearer "
        if not header.startswith(prefix):
            return False
        return hmac.compare_digest(header[len(prefix):], self.grant)

    def claim(self, device: str, claim_id: str = "") -> Optional[str]:
        """Hand out the next test; a repeated ``claim_id`` returns the same answer, so a lost reply can be retried."""
        with self._lock:
            key = (device, claim_id)
            if claim_id and key in self._issued:
                return self._issued[key]
            name = self._queue.popleft() if self._queue else None
            if name is not None:
                self._claimed.setdefault(device, []).append(name)
            if claim_id:
                self._issued[key] = name
            return name

    def claimed_by(self, device: str) -> list[str]:
        with self._lock:
            return list(self._claimed.get(device, []))

    def unclaimed(self) -> list[str]:
        with self._lock:
            return list(self._queue)

    def start(self) -> "SplitQueueServer":
        handler_cls = _make_split_handler(self)
        fd, raw_path = tempfile.mkstemp(prefix="optics_split_", suffix=".key")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(self.grant)
        self.grant_file = Path(raw_path)
        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
        self._httpd.daemon_threads = True
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
        if self.grant_file is not None:
            self.grant_file.unlink(missing_ok=True)
            self.grant_file = None

    def __enter__(self) -> "SplitQueueServer":
        return self.start()

    def __exit__(self, *_exc: object) -> None:
        self.stop()


class _LockedStream:
    """Synchronized line stream shared across per-device plain/jsonl readers."""

    def __init__(self, target: Any, lock: threading.Lock) -> None:
        self._target = target
        self._lock = lock
        self._console = Console(file=target, markup=False, highlight=False, emoji=False, soft_wrap=True, color_system=None)

    def write(self, data: str) -> int:
        with self._lock:
            self._console.print(data, end="")
        return len(data)

    def flush(self) -> None:
        with self._lock:
            self._target.flush()


class _MultiDeviceDisplay:
    """Unified terminal presentation across ``tree``, ``plain``, ``jsonl`` and ``none``."""

    def __init__(self, mode: OutputMode, states: list[DeviceProgress]) -> None:
        self.mode = mode
        self.states = states
        self.by_device = {s.device: s for s in states}
        self._lock = threading.Lock()
        self._out_stream = _LockedStream(sys.stdout, self._lock)
        self._err_stream = _LockedStream(sys.stderr, self._lock)
        self._plain_printers = {
            s.device: EventStreamPrinter(OutputMode.PLAIN, stream=self._out_stream)
            for s in states
        }
        self._console = Console()
        self._live: Optional[Live] = None

    def start(self) -> None:
        if self.mode is OutputMode.TREE:
            self._live = Live(self._build_table(), console=self._console, refresh_per_second=4, transient=False)
            self._live.start()

    def stop(self) -> None:
        if self._live is not None:
            self._live.update(self._build_table(), refresh=True)
            self._live.stop()
            self._live = None

    def on_event(self, device: str, raw_line: str, event: Event) -> None:
        with self._lock:
            state = self.by_device[device]
            self._apply_event(state, event)
            if self._live is not None:
                self._live.update(self._build_table(), refresh=True)
        if self.mode is OutputMode.JSONL:
            self._write_line(self._out_stream, raw_line)
        elif self.mode is OutputMode.PLAIN:
            self._plain_printers[device].write_event(event)

    def on_device_done(self, device: str, returncode: int) -> None:
        with self._lock:
            state = self.by_device[device]
            state.exit_code = returncode
            if state.started_at is not None:
                state.elapsed = time.monotonic() - state.started_at
            state.current_test = ""
            if state.status not in ("STOPPED", "ERROR"):
                if state.errors > 0 or returncode < 0:
                    state.status = "ERROR"
                elif state.failed > 0 or returncode != 0:
                    state.status = "FAIL"
                else:
                    state.status = "PASS"
            if returncode != 0 and not state.last_issue:
                state.last_issue = _summarize_stderr(state.stderr_lines) or f"exited with code {returncode}"
            if self._live is not None:
                self._live.update(self._build_table(), refresh=True)
        if returncode != 0:
            self._emit_failure_note(device, state.last_issue)

    def mark_started(self, device: str) -> None:
        with self._lock:
            state = self.by_device[device]
            state.started_at = time.monotonic()
            state.status = "RUNNING"
            if self._live is not None:
                self._live.update(self._build_table(), refresh=True)

    def mark_stopped(self, device: str) -> None:
        with self._lock:
            self.by_device[device].status = "STOPPED"
            if self._live is not None:
                self._live.update(self._build_table(), refresh=True)

    def print_summary(self, unclaimed: list[str]) -> None:
        if self.mode is OutputMode.NONE:
            return
        if self.mode is OutputMode.JSONL:
            if unclaimed:
                self._write_line(
                    self._err_stream,
                    f"Unclaimed test cases ({len(unclaimed)}): {', '.join(unclaimed)}",
                )
            return
        if self.mode is OutputMode.PLAIN:
            self._write_plain_summary(unclaimed)
            return
        self._print_tree_issues(unclaimed)

    def _apply_event(self, state: DeviceProgress, event: Event) -> None:
        if event.entity_type == EntityType.TEST_CASE:
            self._apply_case_event(state, event)
        elif event.entity_type == EntityType.EXECUTION and event.status in (EventStatus.FAIL, EventStatus.ERROR):
            if event.message:
                state.last_issue = event.message
            if event.status is EventStatus.ERROR:
                state.status = "ERROR"

    @staticmethod
    def _apply_case_event(state: DeviceProgress, event: Event) -> None:
        if event.status is EventStatus.RUNNING:
            state.current_test = event.name
            state.status = "RUNNING"
        elif event.status is EventStatus.PASS:
            state.passed += 1
        elif event.status is EventStatus.FAIL:
            state.failed += 1
            state.last_issue = event.message or state.last_issue or "FAIL"
        elif event.status is EventStatus.ERROR:
            state.errors += 1
            state.last_issue = event.message or state.last_issue or "ERROR"
        elif event.status in (EventStatus.NOT_RUN, EventStatus.SKIPPED):
            state.skipped += 1

    def _build_table(self) -> Table:
        table = Table(title="Device Summary")
        table.add_column("Device", style="bold")
        table.add_column("Status")
        table.add_column("Pass", justify="right", style="green")
        table.add_column("Fail", justify="right", style="red")
        table.add_column("Err", justify="right", style="red")
        table.add_column("Skip", justify="right", style="yellow")
        table.add_column("Activity / Issue")
        table.add_column("Time", justify="right")
        now = time.monotonic()
        for state in self.states:
            elapsed = _device_elapsed(state, now)
            detail = state.current_test or state.last_issue or "-"
            table.add_row(
                state.device,
                Text(state.status, style=_STATUS_STYLES.get(state.status, "")),
                str(state.passed),
                str(state.failed),
                str(state.errors),
                str(state.skipped),
                redact(detail)[:80],
                f"{elapsed:.1f}s",
            )
        return table

    def _emit_failure_note(self, device: str, reason: str) -> None:
        if not reason or self.mode not in (OutputMode.PLAIN, OutputMode.JSONL):
            return
        line = redact(f"[{device}] ERROR: {reason}")
        stream = self._err_stream if self.mode is OutputMode.JSONL else self._out_stream
        self._write_line(stream, line)

    def _write_plain_summary(self, unclaimed: list[str]) -> None:
        lines = ["", "Device summary:"]
        for state in self.states:
            tail = f" - {redact(state.last_issue)}" if state.last_issue and state.status != "PASS" else ""
            lines.append(
                f"  {state.device:<16} {state.status:<7} "
                f"pass={state.passed} fail={state.failed} err={state.errors} skip={state.skipped} "
                f"({state.elapsed:.1f}s){tail}"
            )
        if unclaimed:
            lines.append(f"  Unclaimed test cases: {', '.join(unclaimed)}")
        for line in lines:
            self._write_line(self._out_stream, line)

    def _print_tree_issues(self, unclaimed: list[str]) -> None:
        for state in self.states:
            if state.status in ("FAIL", "ERROR", "STOPPED") and state.last_issue:
                self._console.print(f"[red][{state.device}][/red] {redact(state.last_issue)}")
        if unclaimed:
            self._console.print(f"[red]Unclaimed test cases:[/red] {', '.join(unclaimed)}")

    @staticmethod
    def _write_line(stream: _LockedStream, text: str) -> None:
        stream.write(text.rstrip("\n") + "\n")
        stream.flush()


def _device_elapsed(state: DeviceProgress, now: float) -> float:
    if state.exit_code is not None:
        return state.elapsed
    if state.started_at is not None:
        return now - state.started_at
    return 0.0


def _summarize_stderr(lines: list[str]) -> str:
    cleaned: list[str] = []
    for raw in lines:
        text = _ANSI_RE.sub("", raw)
        for ch in _BOX_BORDER_CHARS:
            text = text.replace(ch, " ")
        text = " ".join(text.split())
        if text and not text.startswith("Run `optics"):
            cleaned.append(text)
    if not cleaned:
        return ""
    return " | ".join(cleaned[-4:])[:300]


def merge_junit_reports(
    out_root: Path,
    suite_name: str,
    states: list[DeviceProgress],
    unclaimed: list[str],
    claimed: Optional[dict[str, list[str]]] = None,
) -> tuple[Path, bool]:
    """Merge per-device ``junit_output.xml`` files into ``out_root/junit_output.xml``; returns ``(path, has_failures)``."""
    out_root.mkdir(parents=True, exist_ok=True)
    merged = ET.Element("testsuites")
    has_failures = bool(unclaimed)

    for state in states:
        xml_path = out_root / state.device / _JUNIT_FILENAME
        suites = _read_device_suites(xml_path, suite_name, state)
        for suite in suites:
            if int(suite.get("failures", "0") or 0) > 0 or int(suite.get("errors", "0") or 0) > 0:
                has_failures = True
            merged.append(suite)
        lost = _lost_claims(suites, (claimed or {}).get(state.device, []))
        if lost:
            has_failures = True
            merged.append(_unfinished_suite(suite_name, state.device, lost))

    if unclaimed:
        merged.append(_unclaimed_suite(suite_name, unclaimed))

    ET.indent(merged, space="  ")
    dest = out_root / _JUNIT_FILENAME
    ET.ElementTree(merged).write(dest, encoding="utf-8", xml_declaration=True)
    return dest, has_failures


def _read_device_suites(
    xml_path: Path, suite_name: str, state: DeviceProgress
) -> list[ET.Element]:
    if xml_path.is_file() and xml_path.stat().st_size > 0:
        try:
            tree = ET.parse(xml_path)  # nosec B314 - reading XML written by our own child worker in this run
            suites = tree.getroot().findall("testsuite")
            if suites:
                for suite in suites:
                    suite.set("device", state.device)
                    name = suite.get("name") or suite_name
                    if f"[{state.device}]" not in name:
                        suite.set("name", f"{name} [{state.device}]")
                return suites
        except ET.ParseError as e:
            internal_logger.warning("Failed to parse JUnit XML for %s: %s", state.device, e)
    return [_synthetic_device_suite(suite_name, state)]


def _synthetic_device_suite(suite_name: str, state: DeviceProgress) -> ET.Element:
    label = f"{suite_name} [{state.device}]"
    suite = ET.Element(
        "testsuite",
        name=label,
        device=state.device,
        tests="1",
        failures="0",
        errors="1",
        skipped="0",
        time=f"{state.elapsed:.3f}",
    )
    reason = redact(
        state.last_issue
        or _summarize_stderr(state.stderr_lines)
        or f"Device {state.device} exited with code {state.exit_code} without writing a JUnit report."
    )
    tc = ET.SubElement(
        suite,
        "testcase",
        name="Device Execution",
        classname=label,
        time=f"{state.elapsed:.3f}",
        status="ERROR",
    )
    err = ET.SubElement(tc, "error", message=reason, type="Error", code=Code.E0102.value)
    err.text = reason
    return suite


def _lost_claims(suites: list[ET.Element], claimed: list[str]) -> list[str]:
    """Test cases a device claimed from the split queue but never wrote a result for."""
    reported = {tc.get("name") for suite in suites for tc in suite.findall("testcase")}
    return [name for name in claimed if name not in reported]


def _unfinished_suite(suite_name: str, device: str, names: list[str]) -> ET.Element:
    label = f"{suite_name} [{device}] unfinished"
    suite = ET.Element(
        "testsuite", name=label, device=device, tests=str(len(names)), failures="0", errors=str(len(names)), skipped="0", time="0"
    )
    msg = f"Device {device} claimed this test case but ended without reporting a result."
    for name in names:
        tc = ET.SubElement(suite, "testcase", name=name, classname=label, time="0", status="ERROR")
        err = ET.SubElement(tc, "error", message=msg, type="Error", code=Code.E0701.value)
        err.text = msg
    return suite


def _unclaimed_suite(suite_name: str, unclaimed: list[str]) -> ET.Element:
    label = f"{suite_name} [unclaimed]"
    suite = ET.Element(
        "testsuite",
        name=label,
        device="unclaimed",
        tests=str(len(unclaimed)),
        failures="0",
        errors=str(len(unclaimed)),
        skipped="0",
        time="0",
    )
    msg = "Test case was not claimed by any device before the run ended."
    for name in unclaimed:
        tc = ET.SubElement(suite, "testcase", name=name, classname=label, time="0", status="ERROR")
        err = ET.SubElement(tc, "error", message=msg, type="Error", code=Code.E0701.value)
        err.text = msg
    return suite


def _pump_stdout(
    proc: subprocess.Popen[str], device: str, display: _MultiDeviceDisplay
) -> None:
    if proc.stdout is None:
        return
    for raw in proc.stdout:
        line = raw.rstrip("\r\n")
        if not line:
            continue
        try:
            event = Event.model_validate_json(line)
        except Exception:
            internal_logger.debug("[%s stdout] %s", device, line)
            continue
        display.on_event(device, line, event)


def _pump_stderr(proc: subprocess.Popen[str], state: DeviceProgress) -> None:
    if proc.stderr is None:
        return
    for line in proc.stderr:
        state.stderr_lines.append(redact(line).rstrip("\r\n"))
        if len(state.stderr_lines) > 200:
            del state.stderr_lines[:100]


def _build_worker_cmd(
    *,
    mode_cmd: str,
    folder_path: str,
    device: str,
    runner: str,
    include: Optional[list[str]],
    exclude: Optional[list[str]],
) -> list[str]:
    cmd = [
        sys.executable,
        "-m",
        "optics_framework.helper.cli",
        mode_cmd,
        folder_path,
        "--device",
        device,
        "--runner",
        runner,
        "--output",
        OutputMode.JSONL.value,
    ]
    if include:
        cmd.extend(["--include", *include])
    if exclude:
        cmd.extend(["--exclude", *exclude])
    return cmd


def _run_one_worker(
    *,
    device: str,
    folder_path: str,
    runner: str,
    mode_cmd: str,
    dev_out_dir: Path,
    include: Optional[list[str]],
    exclude: Optional[list[str]],
    extra_env: dict[str, str],
    display: _MultiDeviceDisplay,
    proc_registry: tuple[threading.RLock, dict[str, subprocess.Popen[str]], threading.Event, list[int]],
) -> int:
    lock, active_procs, cancelled, received_signal = proc_registry
    state = display.by_device[device]
    if cancelled.is_set():
        display.mark_stopped(device)
        return 1
    dev_out_dir.mkdir(parents=True, exist_ok=True)
    cmd = _build_worker_cmd(
        mode_cmd=mode_cmd,
        folder_path=folder_path,
        device=device,
        runner=runner,
        include=include,
        exclude=exclude,
    )
    env = {
        **os.environ,
        **extra_env,
        ENV_DEVICE_OUTPUT_DIR: str(dev_out_dir),
        "PYTHONUNBUFFERED": "1",
    }
    (dev_out_dir / _JUNIT_FILENAME).unlink(missing_ok=True)
    display.mark_started(device)
    try:
        proc = subprocess.Popen(  # nosec B603 - fixed python module argv, shell=False
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=env,
            creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
        )
    except OSError as e:
        state.last_issue = f"Could not start the worker: {plain(e)}"
        display.on_device_done(device, 1)
        return 1
    with lock:
        if cancelled.is_set():
            _stop_child(proc, received_signal[0] if received_signal else signal.SIGINT)
        active_procs[device] = proc
    out_t = threading.Thread(target=_pump_stdout, args=(proc, device, display), daemon=True)
    err_t = threading.Thread(target=_pump_stderr, args=(proc, state), daemon=True)
    out_t.start()
    err_t.start()
    rc = proc.wait()
    out_t.join(timeout=2.0)
    err_t.join(timeout=2.0)
    with lock:
        active_procs.pop(device, None)
    display.on_device_done(device, rc)
    return rc


def _stop_child(proc: subprocess.Popen[str], sig_num: int) -> None:
    """Send ``sig_num`` to a worker; on Windows a CTRL_BREAK event reaches the worker's own process group, so its cleanup runs."""
    try:
        if sys.platform == "win32":
            proc.send_signal(signal.CTRL_BREAK_EVENT)  # type: ignore[attr-defined]  # Windows only; the worker maps it to Ctrl-C
        else:
            proc.send_signal(sig_num)
    except OSError:
        pass


def _signal_children(
    sig_num: int, lock: threading.RLock, active_procs: dict[str, subprocess.Popen[str]], cancelled: threading.Event
) -> None:
    cancelled.set()
    with lock:
        procs = list(active_procs.values())
    for proc in procs:
        if proc.poll() is None:
            _stop_child(proc, sig_num)


def _plan_worker_assignments(
    plan: TargetDevices,
    test_names: list[str],
    runner: str,
    mode_cmd: str,
    include: Optional[list[str]],
    exclude: Optional[list[str]],
) -> tuple[list[tuple[str, Optional[list[str]], Optional[list[str]]]], bool]:
    """Return ``([(device, include, exclude), ...], use_dynamic_queue)`` for selected devices."""
    use_dynamic = plan.split and mode_cmd == "execute" and runner != "pytest"
    if not plan.split:
        return [(dev, include, exclude) for dev in plan.targets], False
    if use_dynamic:
        cap = max(len(test_names), 1)
        active = plan.targets[:cap]
        return [(dev, include, exclude) for dev in active], True
    slices = split_test_slices(test_names, plan.targets)
    return [(dev, part, None) for dev, part in slices], False


def run_devices(
    *,
    folder_path: str,
    plan: TargetDevices,
    test_names: list[str],
    suite_name: str,
    out_root: Path,
    runner: str = "test_runner",
    mode_cmd: str = "execute",
    include: Optional[list[str]] = None,
    exclude: Optional[list[str]] = None,
    output: Optional[OutputMode] = None,
    use_printer: bool = True,
) -> bool:
    """Launch per-device child processes, stream progress, and merge reports; True if all pass."""
    assignments, use_dynamic = _plan_worker_assignments(plan, test_names, runner, mode_cmd, include, exclude)
    states = [DeviceProgress(device=dev) for dev, _inc, _exc in assignments]
    mode = output_mode_for(output, use_printer)
    display = _MultiDeviceDisplay(mode, states)

    proc_lock = threading.RLock()
    active_procs: dict[str, subprocess.Popen[str]] = {}
    cancelled = threading.Event()
    received_signal: list[int] = []

    def _on_signal(signum: int, _frame: object) -> None:
        if not received_signal:
            received_signal.append(signum)
        _signal_children(signum, proc_lock, active_procs, cancelled)

    prev_handlers: dict[int, Any] = {}
    split_server: Optional[SplitQueueServer] = None
    results: list[int] = []
    unclaimed: list[str] = []
    has_report_failures = False
    try:
        prev_handlers = _install_stop_handlers(_on_signal)
        extra_env: dict[str, str] = {}
        if use_dynamic:
            split_server = SplitQueueServer(test_names).start()
            extra_env = {ENV_SPLIT_URL: split_server.url, ENV_SPLIT_GRANT_FILE: str(split_server.grant_file)}
        display.start()
        concurrency = min(plan.jobs, max(len(assignments), 1))
        with ThreadPoolExecutor(max_workers=concurrency) as pool:
            futures = [
                pool.submit(
                    _run_one_worker,
                    device=dev,
                    folder_path=folder_path,
                    runner=runner,
                    mode_cmd=mode_cmd,
                    dev_out_dir=out_root / dev,
                    include=dev_include,
                    exclude=dev_exclude,
                    extra_env=extra_env,
                    display=display,
                    proc_registry=(proc_lock, active_procs, cancelled, received_signal),
                )
                for dev, dev_include, dev_exclude in assignments
            ]
            for fut in as_completed(futures):
                results.append(fut.result())
    finally:
        display.stop()
        claimed: dict[str, list[str]] = {}
        if split_server is not None:
            unclaimed = split_server.unclaimed()
            claimed = {state.device: split_server.claimed_by(state.device) for state in states}
            split_server.stop()
        _restore_stop_handlers(prev_handlers)
        _xml_path, has_report_failures = merge_junit_reports(out_root, suite_name, states, unclaimed, claimed)
        display.print_summary(unclaimed)

    if received_signal:
        sig = received_signal[0]
        if sig == signal.SIGTERM:
            raise SystemExit(143)
        raise KeyboardInterrupt
    return all(rc == 0 for rc in results) and not unclaimed and not has_report_failures


def _install_stop_handlers(handler: Any) -> dict[int, Any]:
    if threading.current_thread() is not threading.main_thread():
        return {}
    return {sig: signal.signal(sig, handler) for sig in _STOP_SIGNALS}


def _restore_stop_handlers(previous: dict[int, Any]) -> None:
    if threading.current_thread() is not threading.main_thread():
        return
    for sig, prev in previous.items():
        signal.signal(sig, prev)
