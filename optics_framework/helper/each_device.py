"""Run one suite on several devices of the devices block at the same time: one ``optics execute --device`` process each.

A process each, not a thread: logging, stop signals and the live printer belong to the process, and a driver that
crashes takes only its own device's run with it."""
import json
import os
import signal
import subprocess  # nosec B404
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional, TextIO
from xml.etree import ElementTree as ET  # nosec B405 - the reports were written by the runs this module started

from optics_framework.common.error import Code
from optics_framework.common.runner.event_stream import OutputMode, resolve_output_mode
from optics_framework.helper.abort import abort_with_panel
from optics_framework.helper.execute import find_files, one_device_problems, output_root, read_test_cases

REPORT = "junit_output.xml"


@dataclass
class DeviceRun:
    """One device's run of the suite: its process, its output folder and how it ended."""
    device: str
    output: Path
    process: Optional[subprocess.Popen] = None
    returncode: Optional[int] = None
    lines: List[str] = field(default_factory=list)


class _Lines:
    """Writes the lines of every run to one stream, a whole line at a time."""

    def __init__(self, stream: TextIO) -> None:
        self.stream = stream
        self.lock = threading.Lock()

    def write(self, line: str) -> None:
        encoding = getattr(self.stream, "encoding", None) or "utf-8"
        with self.lock:
            self.stream.write(line.encode(encoding, "replace").decode(encoding) + "\n")
            self.stream.flush()


def run_each_device(
    folder_path: str,
    devices: List[str],
    jobs: Optional[int] = None,
    runner: str = "test_runner",
    include: Optional[List[str]] = None,
    exclude: Optional[List[str]] = None,
    output: OutputMode = OutputMode.AUTO,
) -> bool:
    """Run the project on each of ``devices`` (every device of the block when empty); True when every device passed.

    Each run writes to ``<output>/<device>/``; this run then writes ``<output>/junit_output.xml`` with one test suite
    for each device."""
    test_case_files, *_, config = find_files(folder_path)
    if config is None or not config.devices:
        abort_with_panel(["--each-device runs the suite on each device of the devices block, "
                          "and config.yaml has no devices block."], Code.E0503.value)
    chosen = list(dict.fromkeys(devices)) or list(config.devices)
    test_cases = read_test_cases(test_case_files)
    problems = [problem for device in chosen for problem in one_device_problems(test_cases, config.devices, device)]
    if problems:
        abort_with_panel(list(dict.fromkeys(problems)), Code.E0503.value)
    if jobs is not None and jobs < 1:
        abort_with_panel([f"--jobs {jobs}: give how many devices run at the same time, 1 or more."], Code.E0503.value)

    root = Path(output_root(config, folder_path))
    runs = [DeviceRun(device, root / device) for device in chosen]
    mode = resolve_output_mode(output)
    shown, logs = _Lines(sys.stdout), _Lines(sys.stderr)
    command = _command(folder_path, runner, mode, include, exclude)
    stopped = _forward_stops(runs)
    try:
        with ThreadPoolExecutor(max_workers=jobs or len(runs)) as pool:
            list(pool.map(lambda run: _run(run, command, mode, shown, logs, stopped), runs))
    finally:
        stopped.restore()
    _write_report(root, runs, config.name or Path(folder_path).resolve().name)
    if mode is not OutputMode.NONE:
        # A jsonl stdout carries only events.
        summary = logs if mode is OutputMode.JSONL else shown
        for line in _summary(runs):
            summary.write(line)
    if stopped.signum is not None:
        raise SystemExit(128 + stopped.signum)
    return all(run.returncode == 0 for run in runs)


def _command(folder_path: str, runner: str, mode: OutputMode, include, exclude) -> List[str]:
    # Lines from several processes cannot share one live tree, so a terminal gets plain lines.
    shown = mode if mode in (OutputMode.JSONL, OutputMode.NONE) else OutputMode.PLAIN
    command = [sys.executable, "-m", "optics_framework.helper.cli", "execute", folder_path,
               "--runner", runner, "--output", shown.value]
    if include:
        command += ["--include", *include]
    if exclude:
        command += ["--exclude", *exclude]
    return command


def _run(run: DeviceRun, command: List[str], mode: OutputMode, shown: _Lines, logs: _Lines, stopped: "_Stops") -> None:
    if stopped.signum is not None:
        return
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "OPTICS_NO_UPDATE_CHECK": "1"}
    run.process = subprocess.Popen(  # nosec B603 - this interpreter and the user's own arguments, no shell
        [*command, "--device", run.device], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        encoding="utf-8", errors="replace", env=env, start_new_session=os.name != "nt",
    )
    errors = threading.Thread(target=_copy, args=(run.process.stderr, logs, f"[{run.device}] "), daemon=True)
    errors.start()
    for line in run.process.stdout or ():
        line = line.rstrip("\n")
        shown.write(_with_device(line, run.device) if mode is OutputMode.JSONL else f"[{run.device}] {line}")
    run.returncode = run.process.wait()
    errors.join()


def _copy(stream: Optional[TextIO], lines: _Lines, prefix: str) -> None:
    for line in stream or ():
        lines.write(prefix + line.rstrip("\n"))


def _with_device(line: str, device: str) -> str:
    """A run's JSON event with the device it ran on; a line that is not an event passes as it is."""
    try:
        event = json.loads(line)
    except json.JSONDecodeError:
        return line
    return json.dumps({**event, "device": device}, ensure_ascii=True) if isinstance(event, dict) else line


class _Stops:
    """Ctrl-C and SIGTERM end every run through its own cleanup, so each still writes its report."""

    def __init__(self, runs: List[DeviceRun]) -> None:
        self.runs = runs
        self.signum: Optional[int] = None
        self.previous: dict = {}

    def stop(self, signum: int, _frame) -> None:
        self.signum = signum
        for run in self.runs:
            if run.process is None or run.process.poll() is not None:
                continue
            if os.name != "nt":
                run.process.send_signal(signum)
            elif signum != signal.SIGINT:
                # Ctrl-C reaches every process of a Windows console by itself; SIGTERM does not.
                run.process.terminate()

    def restore(self) -> None:
        for signum, handler in self.previous.items():
            signal.signal(signum, handler)


def _forward_stops(runs: List[DeviceRun]) -> _Stops:
    stops = _Stops(runs)
    if threading.current_thread() is threading.main_thread():
        stops.previous = {signum: signal.signal(signum, stops.stop) for signum in (signal.SIGINT, signal.SIGTERM)}
    return stops


def _write_report(root: Path, runs: List[DeviceRun], suite: str) -> None:
    """One report of every device's run: each device's test suites, named with the device."""
    merged = ET.Element("testsuites")
    for run in runs:
        name = f"{suite} [{run.device}]"
        for found in _suites(run):
            found.set("name", name)
            for case in found.iter("testcase"):
                case.set("classname", name)
            properties = found.find("properties")
            if properties is None:
                properties = ET.SubElement(found, "properties")
            ET.SubElement(properties, "property", name="device", value=run.device)
            merged.append(found)
    ET.indent(merged)
    root.mkdir(parents=True, exist_ok=True)
    ET.ElementTree(merged).write(root / REPORT, encoding="utf-8", xml_declaration=True)


def _suites(run: DeviceRun) -> List[ET.Element]:
    """The test suites of a device's report, or one that says why the device has none."""
    try:
        return ET.parse(run.output / REPORT).getroot().findall("testsuite")  # nosec B314
    except (OSError, ET.ParseError):
        suite = ET.Element("testsuite", tests="1", errors="1", failures="0")
        case = ET.SubElement(suite, "testcase", name="Start")
        message = (f"The run on {run.device} did not start: the run was stopped first." if run.returncode is None
                   else f"The run on {run.device} wrote no report (exit code {run.returncode}).")
        ET.SubElement(case, "error", message=message, type="Error").text = message
        return [suite]


def _summary(runs: List[DeviceRun]) -> List[str]:
    """One line for each device: whether its run passed and where its output is."""
    width = max(len(run.device) for run in runs)
    lines = ["", "Devices:"]
    for run in runs:
        status = {0: "PASS", None: "NOT RUN"}.get(run.returncode, "FAIL")
        lines.append(f"  {run.device:<{width}}  {status:<7}  {run.output}")
    return lines
