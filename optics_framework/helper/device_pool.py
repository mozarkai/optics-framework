"""``optics execute --on``: one suite on several devices of the devices block at once, each device in a process of its own.

Each device runs the project as a devices run of that device alone (``pool_worker``), so its stack, its values, its
captures and its own report are those of any devices run. The pool reads every device's events, shows them, and writes
one report with a test suite for each device. With ``split`` the devices share the test cases instead of each running
them all: a device takes the next one when it is free, longest first by the times of the last report.
"""
import asyncio
import multiprocessing
import signal
import sys
import time
from collections import Counter, defaultdict, deque
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime
from multiprocessing.connection import Connection, wait
from multiprocessing.process import BaseProcess
from pathlib import Path
from statistics import fmean
from typing import Optional
from xml.etree import ElementTree  # nosec B405 - reads only the report this command wrote

from optics_framework.common.error import Code, OpticsError
from optics_framework.common.events import EntityType, Event, EventStatus
from optics_framework.common.Junit_eventhandler import JUnitEventHandler, run_plan, suite_name
from optics_framework.common.logging_config import console_logs_to_stderr
from optics_framework.common.models import CaseKind, DeviceStep
from optics_framework.common.runner.event_stream import OutputMode, output_mode_for, prints_lines
from optics_framework.common.runner.flaky_runs import emit_flaky_cases
from optics_framework.common.runner.repeat_trace import RepeatTrace
from optics_framework.helper.abort import abort_with_panel
from optics_framework.helper.case_selection import select_devices
from optics_framework.helper.execute import BaseRunner, RunnerArgs, dry_run_note, dry_run_project, ignore_stops, stops
from optics_framework.helper.lease_broker import Broker
from optics_framework.helper.pool_checkpoint import Checkpoint, CheckpointError, check_suite, open_checkpoint
from optics_framework.helper.pool_report import PoolRun, write_report
from optics_framework.helper.pool_view import Grid, Lines, PoolView
from optics_framework.helper.pool_worker import Answer, Ask, Assignment, work

_ENDED = (EventStatus.PASS, EventStatus.FAIL, EventStatus.ERROR)
# The device, not the app: its session could not start (a device that died between test cases), or it ended.
_DEVICE_GONE = (Code.E0102.value, Code.E0106.value)
_WRAPPED = (CaseKind.SETUP.value, CaseKind.TEARDOWN.value)
_MEETING_KEYWORDS = frozenset({"wait_for_devices", "check_across_devices"})
_STOP_CHECK_S = 0.5


class _Project(BaseRunner):
    """The project as each device reads it, checked once before any device starts; it opens nothing."""

    def __init__(self, args: RunnerArgs, on: list[str], checkpointed: bool = False):
        self.on = on
        self.checkpointed = checkpointed
        super().__init__(args)

    def _uses_device_meeting(self) -> bool:
        modules = self.modules_data.modules
        pending = [str(step) for steps in self.filtered_test_cases.values() for step in steps]
        seen: set[str] = set()
        while pending:
            name = pending.pop().removeprefix("!").strip()
            if name in seen or name not in modules:
                continue
            seen.add(name)
            for keyword, params in modules[name]:
                if "_".join(keyword.split()).lower() in _MEETING_KEYWORDS:
                    return True
                # A module named through a param, positional or `module_name=Meeting`, is followed as the runner binds it.
                pending.extend([keyword, *params, *(param.partition("=")[2] for param in params)])
        return False

    def _exit_wrong_devices(self) -> None:
        if self.runner != "test_runner":
            abort_with_panel([f"--on runs the suite with the test_runner, and this run asks for {self.runner}."], Code.E0503.value)
        if not self.config.devices:
            abort_with_panel(["--on names devices of the devices block in config.yaml, and it has no such block."], Code.E0503.value)
        named = sorted({step.device for steps in self.filtered_test_cases.values() for step in steps if isinstance(step, DeviceStep)})
        if named:
            abort_with_panel([
                f"Steps of the selected test cases name their devices ({', '.join(named)}), so those devices take turns in one run.",
                "--on runs a suite whose steps name no device, on each device it names.",
            ], Code.E0503.value)
        if self.repeat > 1 and self._uses_device_meeting():
            abort_with_panel([
                "--repeat splits attempts across devices, so Wait For Devices and Check Across Devices would see only one device.",
                "Run without --repeat when selected test cases use cross-device meetings.",
            ], Code.E0503.value)
        try:
            selected = select_devices(list(self.config.devices), self.on)
        except OpticsError as error:
            abort_with_panel(error.message.splitlines(), error.code.value, status=3)
        # An entry that leases several devices is that many devices of the pool, each named after it.
        self.entries = {device: entry for entry in selected for device in self.config.leased_names(entry)}
        self.devices = list(self.entries)

    def _initialize_logging(self) -> None:
        if not self.checkpointed:
            super()._initialize_logging()

    def _setup_session(self) -> None:
        return None


@dataclass
class _Device:
    name: str
    process: BaseProcess
    link: Connection
    # Only the pool writes to it, and only a stop: a pipe and not os.kill, which on Windows ends a process at once.
    stops: Connection
    # The test case handed to it, from the answer until it asks again: its suite setup may run before it begins.
    assigned: Optional[str] = None
    case: Optional[str] = None
    held: list[Event] = field(default_factory=list)
    lost: Optional[str] = None
    # The code of its last failed test case: a failed suite setup's code is why it hands its cases back.
    failed_code: str = ""
    running: bool = False
    meeting: Optional[Connection] = None
    finished: set[Optional[str]] = field(default_factory=set)


class _Pool:
    def __init__(self, project: _Project, split: bool, checkpoint: Checkpoint | None = None):
        self.project, self.split = project, split
        self.output_dir = Path(project.config.execution_output_path or Path(project.folder_path) / "execution_output")
        self.checkpoint = checkpoint
        if checkpoint is not None:
            self.output_dir = checkpoint.path
        self.trace = RepeatTrace(self.output_dir) if project.repeat > 1 else None
        self.plan = run_plan(project.execution_queue)
        tests = [case.name for case in self.plan if case.kind == CaseKind.TEST.value]
        # Shared when the devices split the suite; each device's own, in file order, when each runs it all.
        if checkpoint is not None:
            tests = [case for case in tests if case not in checkpoint.previous
                     or (checkpoint.replay and checkpoint.previous[case].events is None)]
        elif split and self.trace is None:
            tests = _longest_first(tests, _times(self.output_dir / "junit_output.xml"))
        self.queue: deque[str] = deque(tests if split else ())
        self.own = {device: deque(tests) for device in ([] if split else project.devices)}
        # A repeat compares devices, so no device runs ahead of another on attempts of the same test case.
        self.attempt_of = {case.name: case.repeat["logical_case"] for case in self.plan if case.repeat}
        self.attempts: dict[str, Counter] = defaultdict(Counter)
        report_dir = checkpoint.output if checkpoint is not None else self.output_dir
        self.report = JUnitEventHandler(report_dir / "junit_output.xml", suite_name=suite_name(project.config), per_device=True)
        self.view = _view(project.output, [case.name for case in self.plan if case.kind not in _WRAPPED], project.devices)
        self.devices: dict[Connection, _Device] = {}
        self.waiting: deque[_Device] = deque()
        # Each meeting, by its test case and its point, with the devices there: (their meeting number, their value).
        self.points: dict[tuple[Optional[str], str], dict[str, tuple[int, Optional[str]]]] = {}
        self.moved: dict[str, tuple[str, str]] = {}
        self.problems: dict[str, str] = {}
        # Why each device stopped taking test cases before the queue ran out, with the code of that cause.
        self.stopped: dict[str, tuple[str, str]] = {}
        self.notes: dict[str, list[str]] = defaultdict(list)
        self.results: dict[str, dict[str, Event]] = defaultdict(dict)
        self.opened: set[str] = set()
        self.stopping = 0
        self._stops_seen = 0
        self.loop = asyncio.new_event_loop()
        run = f"{self.report.suite_name or Path(project.folder_path).name} {datetime.now():%Y-%m-%d %H:%M:%S}"
        try:
            self.broker = Broker(project.config, project.entries, run)
        except OpticsError as error:
            abort_with_panel(error.message.splitlines(), error.code.value)
        self.leased: dict[str, str] = {}
        self.aborted_meetings: set[tuple[Optional[str], str]] = set()

    def run(self) -> bool:
        started = time.monotonic()
        for device in self.project.devices:
            self.report.plan_run(device, [] if self.split else self.plan)
        # The report is written under the pool's own handler too: a stop that comes while it is written, as a CI
        # runner's Ctrl-Break 7.5 s after its Ctrl-C, finds no device left to end instead of cutting it short. The
        # caller's handlers come back with the block, and the stop raises right after it.
        with stops(self._stop):
            try:
                self._run_workers()
                self._publish_report(started)
            finally:
                self.loop.close()
                if self.trace is not None:
                    self.trace.close()
        if self.stopping:
            raise KeyboardInterrupt if self.stopping == signal.SIGINT else SystemExit(128 + self.stopping)
        statuses = [case.get("status") for case in self.report.testsuites.iter("testcase")]
        return bool(statuses) and all(status == EventStatus.PASS.value for status in statuses)

    def _run_workers(self) -> None:
        with self.view:
            try:
                self._restore_results()
                if self.checkpoint is None or self.queue:
                    for name, error in self.broker.check().items():
                        self._problem(name, [error.summary], error.code.value)
                    self._start_due()
                    self._serve()
                self._report_interruptions()
            except BaseException:
                self._abort_workers()
                raise
            finally:
                self.leased = self.broker.finish()
            for name, phone in self.leased.items():
                self.notes[name].append(phone)

    def _publish_report(self, started: float) -> None:
        self._leftovers()
        self.report.close()
        flaky = self.trace.publish(self.report.testsuites) if self.trace is not None else []
        elapsed = time.monotonic() - started
        page = write_report(PoolRun(
            project=self.report.suite_name or Path(self.project.folder_path).name, devices=self.project.devices,
            split=self.split, elapsed=elapsed, suites=self.report.testsuites, notes=dict(self.notes),
            output_dir=self.output_dir, repeat=self.project.repeat, flaky=flaky,
            staged_dir=self.checkpoint.output if self.checkpoint is not None else None,
            case_order=tuple(case.name for case in self.plan) if self.trace is not None else ()))
        if self.checkpoint is not None:
            self.report.output_path.replace(self.output_dir / "junit_output.xml")
        self.view.summary([*self._summary(elapsed), "", f"Report: {page}"])
        emit_flaky_cases(flaky, self.project.output)

    def _restore_results(self) -> None:
        if self.checkpoint is None:
            return
        for record in self.checkpoint.previous.values():
            if record.events:
                for event in record.events:
                    self._commit(event)
                    if event.entity_type == EntityType.TEST_CASE:
                        self.loop.run_until_complete(self.view.on_event(event))

    def _report_interruptions(self) -> None:
        if self.checkpoint is None:
            return
        left = set()
        for case, device, attempt in self.checkpoint.assignments():
            left.add(case)
            event = Event(
                entity_type=EntityType.TEST_CASE, entity_id=f"{attempt}:{device}:{case}", name=case,
                status=EventStatus.ERROR, code=Code.E0706.value,
                message="Interrupted: the pool has no settled result. Review side effects before requesting replay.",
                extra={"kind": CaseKind.TEST.value, "device": device, "pool_attempt": attempt, "interrupted": "true"},
            )
            self._commit(event)
            self.loop.run_until_complete(self.view.on_event(event))
        self.queue = deque(case for case in self.queue if case not in left)
        for case, device, attempt in self.checkpoint.replays():
            self.notes[device].append(f'Interrupted assignment replayed: "{case}" ({attempt}/{device}).')

    def _abort_workers(self) -> None:
        """Close every worker's pipes on a pool exception and release every leased session so nothing leaks or hangs."""
        active = list(self.devices.values())
        self.broker.cancel()
        for device in active:
            for pipe in (device.stops, device.link, device.meeting):
                if pipe is not None:
                    with suppress(OSError):
                        pipe.close()
        deadline = time.monotonic() + 15.0
        for device in active:
            device.process.join(timeout=max(0.0, deadline - time.monotonic()))
            if device.process.is_alive():
                device.process.kill()
                device.process.join(timeout=1.0)
            self.broker.ended(device.name)
        self.devices.clear()

    def _serve(self) -> None:
        """Read every device's pipes until the last device ends and no leased device waits to start."""
        while self.devices or self.broker.waiting():
            # A stop comes in a signal handler, which sends nothing: the loop answers the waiting devices.
            meetings = {device.meeting: device for device in self.devices.values() if device.meeting}
            links = [*self.devices, *meetings]
            if not links:
                # Only leased devices that wait to start: nothing to read until one starts.
                time.sleep(_STOP_CHECK_S)
            for link in wait(links, timeout=_STOP_CHECK_S) if links else ():
                # A device that ended in this round closed both its pipes; the other may be in the list too.
                if link in meetings and meetings[link].meeting is link:
                    self._meet(meetings[link])
                elif link in self.devices:
                    self._read(self.devices[link])
            self._hand_out()
            self._start_due()
            self._release()

    def _start_due(self) -> None:
        """Start each device whose provider has a device for it now; start none once the run stops, or, when the
        devices split the suite, once every test case has a device."""
        if self.stopping or (self.split and not self.queue and not self._busy()):
            self._cancel_waiting()
            return
        if self.split and not self.queue:
            self.broker.pause()
            return
        starting, refused = self.broker.due()
        for name, error in refused.items():
            self._problem(name, [error.summary], error.code.value)
        for name, capabilities in starting:
            if not self.stopping:
                self._start(name, capabilities)

    def _cancel_waiting(self) -> None:
        for name in self.broker.cancel():
            if not self.stopping:
                self._note(name, "not started: every test case had a device", status=EventStatus.NOT_RUN)

    def _busy(self) -> bool:
        return any(device.assigned or device.case for device in self.devices.values())

    def _start(self, name: str, capabilities: Optional[dict]) -> None:
        # spawn on every OS: fork is unsafe once a process has threads, and macOS libraries start them.
        context = multiprocessing.get_context("spawn")
        project = self.project
        ours, theirs = context.Pipe()
        meet_ours, meet_theirs = context.Pipe()
        stop_read, stop_write = context.Pipe(duplex=False)
        entry = project.entries[name]
        leased = project.config.devices[entry].lease is not None
        trace_target = self.trace.target() if self.trace is not None else None
        assignment = Assignment(project.folder_path, name, project.config.include, project.config.exclude, self.split,
                                entry, capabilities, leased=leased, repeat=project.repeat, trace=trace_target,
                                pool_output=str(self.checkpoint.output) if self.checkpoint is not None else None)
        process = context.Process(target=work, args=(theirs, meet_theirs, stop_read, assignment), name=f"optics {name}")
        process.start()
        theirs.close()
        meet_theirs.close()
        # The device's end only: when this process ends, however it ends, the device reads the end of the pipe.
        stop_read.close()
        self.devices[ours] = _Device(name, process, ours, stop_write, meeting=meet_ours)

    def _stop(self, signum: int, _frame: object) -> None:
        self._stops_seen += 1
        if self._stops_seen >= 3:
            for device in self.devices.values():
                device.process.kill()
            return
        if self._stops_seen == 2:
            # Forward a second stop (e.g. CI SIGTERM after SIGINT) so connecting devices drop their hold while running ones finish teardown.
            for device in self.devices.values():
                _send(device, signum)
            return
        self.stopping = signum
        for device in self.devices.values():
            if device.running:
                _send(device, signum)

    def _read(self, device: _Device) -> None:
        try:
            kind, *body = device.link.recv()
        except (EOFError, OSError):
            kind, body = None, []
            self._ended(device)
        match kind:
            case Ask.EVENT:
                if not device.running:
                    device.running = True
                    # A device that was connecting when the stop came is told now: a second stop there would cut its
                    # connect short and leave the server a session that nothing ends.
                    if self.stopping:
                        _send(device, self.stopping)
                self._event(device, Event.model_validate(body[0]))
            case Ask.PROBLEM:
                self._problem(device.name, *body)
            case Ask.TAKE:
                self._settle(device)
                device.assigned = None
                self.waiting.append(device)
            case Ask.BEGIN:
                device.case = body[0]
            case Ask.SESSION:
                self.broker.opened(device.name, body[0])
            case Ask.GIVE_BACK:
                self._give_back(device)
                if device.assigned in self.attempt_of:
                    self.attempts[device.name][self.attempt_of[device.assigned]] -= 1
                self.queue.appendleft(device.assigned)
                device.assigned, device.case, device.held = None, None, []
                _tell(device.link, (Answer.LOST,) if device.lost or self.stopping else (Answer.DONE,))
        self._hand_out()

    def _event(self, device: _Device, event: Event) -> None:
        # The pool decides how the run went; each device's own verdict is in its own report.
        if event.entity_type == EntityType.EXECUTION:
            return
        extra = {**event.extra, "device": device.name}
        if self.checkpoint is not None:
            extra["pool_attempt"] = self.checkpoint.attempt
        if event.entity_type == EntityType.TEST_CASE and event.name in self.moved and event.name == device.case:
            extra["moved_from"] = self.moved[event.name][0]
        event = event.model_copy(update={"extra": extra})
        # The runner gives a test case ERROR only when the driver's session is gone, whatever code the driver raised.
        gone = event.status is EventStatus.ERROR or (event.status is EventStatus.FAIL and event.code in _DEVICE_GONE)
        if event.entity_type == EntityType.TEST_CASE and event.status in (EventStatus.FAIL, EventStatus.ERROR):
            device.failed_code = event.code or ""
        if event.entity_type == EntityType.TEST_CASE and gone and not device.lost:
            self._mark_lost(device, event)
        self.loop.run_until_complete(self.view.on_event(event))
        if device.case is None:
            self._commit(event)
        else:
            device.held.append(event)

    def _mark_lost(self, device: _Device, event: Event) -> None:
        device.lost = event.message.splitlines()[0] if event.message else "session lost"
        self.stopped[device.name] = (f"lost: {device.lost}", Code.E0106.value)
        if not self.split:
            # What the device has not started is not run on any device: an error, with why.
            self._note(device.name, f"lost: {device.lost}", event.code)
            self.report.plan_run(device.name, self.plan, start_error=f"{device.name} was lost: {device.lost}",
                                 start_code=event.code or "")

    def _meet(self, device: _Device) -> None:
        try:
            number, case, point, value = device.meeting.recv()
        except (EOFError, OSError):
            device.meeting = None
            return
        self.points.setdefault((case, point), {})[device.name] = (number, value)

    def _coming_for_meeting(self, here: dict[str, _Device], case: Optional[str]) -> set[str]:
        if self.split:
            return {name for name, device in here.items() if case is not None and device.assigned == case}
        return {name for name, device in here.items() if case not in device.finished} | self.broker.waiting_names()

    def _release(self) -> None:
        """Let a meeting go once every device that will come is there: all at once, each with every value.

        A device comes when it still has the meeting's test case to run, or, when the devices split the suite, when it
        holds that test case now; a device that ended the test case without coming is not waited for. With a split
        suite, a meeting in a suite setup or teardown waits for no other device: an idle one runs neither."""
        here = {device.name: device for device in self.devices.values() if not device.lost and device.meeting}
        blocked = not self.split and self.broker.blocked()
        ready = [
            meeting for meeting, arrived in self.points.items()
            if meeting in self.aborted_meetings or blocked or self._coming_for_meeting(here, meeting[0]) <= arrived.keys()
        ]
        for meeting in ready:
            arrived = self.points.pop(meeting)
            aborted = blocked or meeting in self.aborted_meetings
            if aborted:
                self.aborted_meetings.add(meeting)
            values = {name: arrived[name][1] for name in self.project.devices if name in arrived and name in here}
            for name in values:
                _tell(here[name].meeting, (arrived[name][0], None if aborted else values))

    def _hand_out(self) -> None:
        """Answer the devices that wait for a test case, in the order they asked.

        When they split the suite and the queue is empty, a device waits while another still runs a case: a device
        lost on it hands it back. In a repeat, a device that is ahead on every queued case waits for the others."""
        still: deque[_Device] = deque()
        while self.waiting:
            device = self.waiting.popleft()
            answer = self._answer(device)
            if answer is None:
                still.append(device)
            else:
                if self.checkpoint is not None and answer[0] is Answer.RUN:
                    self.checkpoint.assign(answer[1], device.name)
                _tell(device.link, answer)
        self.waiting = still

    def _answer(self, device: _Device) -> Optional[tuple]:
        """What to tell a waiting device now, or None while it must keep waiting."""
        queue = self.queue if self.split else self.own[device.name]
        if device.lost or self.stopping:
            return (Answer.LOST,)
        if queue:
            device.assigned = self._take(queue, device)
            return None if device.assigned is None else (Answer.RUN, device.assigned)
        if self.split and any(other.assigned for other in self.devices.values()):
            return None
        return (Answer.DONE,)

    def _take(self, queue: deque[str], device: _Device) -> Optional[str]:
        """The first queued case ``device`` is not ahead on; every case outside a repeat qualifies."""
        live = [other.name for other in self.devices.values() if not other.lost and other.name not in self.stopped] or [device.name]
        for case in queue:
            attempt = self.attempt_of.get(case)
            if attempt is None or self.attempts[device.name][attempt] <= min(self.attempts[name][attempt] for name in live):
                queue.remove(case)
                if attempt is not None:
                    self.attempts[device.name][attempt] += 1
                return case
        return None

    def _give_back(self, device: _Device) -> None:
        """Note why ``device`` hands its test case back: the reason its run skipped the case, as a failed suite setup."""
        skipped = (event.message for event in device.held
                   if event.entity_type == EntityType.TEST_CASE and event.status is EventStatus.NOT_RUN and event.message)
        why = next(skipped, "it could not run it").splitlines()[0]
        self.stopped[device.name] = (why, device.failed_code)
        self._note(device.name, f'gave "{device.assigned}" back: {why}', device.failed_code or None)

    def _settle(self, device: _Device, ended: bool = False) -> None:
        """Report the test case ``device`` ran, or, when the device was lost on it, hand it to another device once."""
        case, held = device.case, device.held
        if case is None:
            return
        device.case, device.held = None, []
        device.finished.add(case)
        gone = device.lost or ("its process ended" if ended else None)
        if self.split and gone and not self.stopping:
            # A case that loses a second device keeps its error: it may be what ends them.
            if case not in self.moved and self._others(device):
                self.moved[case] = (device.name, gone)
                self.queue.appendleft(case)
                self.view.moved(case, device.name)
                self._note(device.name, f'lost: {gone}; "{case}" goes to another device')
                return
            self._note(device.name, f"lost: {gone}")
        if self.checkpoint is not None and (self.stopping or ended or not self.checkpoint.settle(case, held)):
            return
        for event in held:
            self._commit(event)

    def _note(self, device: str, message: str, code: Optional[str] = None, status: EventStatus = EventStatus.ERROR) -> None:
        self.notes[device].append(message + (f" [{code}]" if code else ""))
        self.view.note(device, message, code, status)

    def _others(self, device: _Device) -> bool:
        """Another device may still run a case: one that runs and is not lost, or a leased one that waits to start."""
        return self.broker.waiting() or any(other is not device and not other.lost for other in self.devices.values())

    def _problem(self, name: str, lines: list[str], code: str) -> None:
        self.problems[name] = lines[0]
        self.stopped[name] = (f"did not start: {lines[0]}", code)
        self._note(name, f"did not start: {lines[0]}", code)
        if not self.split:
            self.report.plan_run(name, self.plan, start_error=lines[0], start_code=code)

    def _ended(self, device: _Device) -> None:
        del self.devices[device.link]
        if device in self.waiting:
            self.waiting.remove(device)
        device.link.close()
        device.stops.close()
        if device.meeting:
            device.meeting.close()
            device.meeting = None
        device.process.join()
        self.broker.ended(device.name)
        code = device.process.exitcode
        running_case = device.case
        running_event = next(
            (ev for ev in device.held if ev.entity_type == EntityType.TEST_CASE and ev.name == running_case),
            None,
        ) if running_case is not None else None
        begun = running_case is not None
        self._settle(device, ended=code != 0)
        # A case it was handed but never began, as when it ended in its suite setup, is another device's to run.
        if self.split and device.assigned and not begun:
            self.queue.appendleft(device.assigned)
        device.assigned = None
        if not self.split and code != 0 and not self.stopping:
            reason = f"its process ended with code {code}"
            self._note(device.name, reason)
            if running_case is not None and device.name not in self.results.get(running_case, {}):
                crashed = Event(
                    entity_type=EntityType.TEST_CASE,
                    entity_id=running_event.entity_id if running_event is not None else f"{device.name}:{running_case}:ended",
                    name=running_case,
                    status=EventStatus.ERROR,
                    message=f"{device.name}: {reason}",
                    code=Code.E0701.value,
                    extra={"device": device.name, "kind": CaseKind.TEST.value},
                )
                self.loop.run_until_complete(self.view.on_event(crashed))
                self._commit(crashed)
            self.report.plan_run(device.name, self.plan, start_error=f"{device.name}: {reason}", start_code=Code.E0701.value)

    def _leftovers(self) -> None:
        """Report the test cases no device took, in a suite of their own."""
        if not self.queue:
            return
        left = set(self.queue)
        if self.stopping:
            reason, code = None, ""
        elif self.problems.keys() >= set(self.project.devices):
            reason = "No device started: " + "; ".join(f"{name}: {self.problems[name]}" for name in self.project.devices)
            causes = {self.stopped[name][1] for name in self.project.devices}
            lease_codes = ({Code.E0107.value}, {Code.E0108.value})
            code = causes.pop() if causes in lease_codes else Code.E0102.value
        else:
            why = [(name, *self.stopped[name]) for name in self.project.devices if name in self.stopped]
            reason = "No device was left to run it" + (": " + "; ".join(f"{name}: {text.rstrip('.')}" for name, text, _ in why) if why else "") + "."
            code = next((code for _, _, code in why if code), Code.E0106.value)
        self.report.plan_run("", [case for case in self.plan if case.name in left], start_error=reason, start_code=code)

    def _commit(self, event: Event) -> None:
        device = event.extra["device"]
        if event.entity_type == EntityType.TEST_CASE:
            if event.status is EventStatus.RUNNING:
                self.opened.add(event.entity_id)
            elif event.status in _ENDED:
                if event.entity_id not in self.opened:
                    # The on-screen error check reports a failed test case that never started.
                    self._deliver(event.model_copy(update={"status": EventStatus.RUNNING}))
                if event.extra.get("kind") == CaseKind.TEST.value:
                    self.results[event.name][device] = event
        self._deliver(event)

    def _deliver(self, event: Event) -> None:
        self.loop.run_until_complete(self.report.on_event(
            event.model_copy(update={"extra": {**event.extra, "session_id": event.extra["device"]}})))

    def _summary(self, elapsed: float) -> list[str]:
        ran = sum(len(by_device) for by_device in self.results.values())
        busy = sum(result.elapsed or 0.0 for by_device in self.results.values() for result in by_device.values())
        devices = len(self.project.devices)
        if any(self.project.config.devices[entry].lease for entry in self.project.entries.values()):
            devices = len({device for by_device in self.results.values() for device in by_device})
        lines = [f"{ran} test case runs on {devices} device{'s' * (devices > 1)} in {_duration(elapsed)}"
                 + (f" ({_duration(busy)} of test case time)" if self.split else "")]
        order = self.project.devices
        differs = [line for case, by_device in self.results.items() if (line := _differs(case, by_device, order))]
        if differs:
            lines += ["", "Differs by device:", *differs]
        if self.leased:
            lines += ["", "Leased:", *(f"  {device}: {phone}" for device, phone in self.leased.items())]
        if self.moved:
            lines += ["", "Moved:", *(f'  "{case}": from {origin} ({why}) to {self._ran_on(case)}'
                                      for case, (origin, why) in self.moved.items())]
        return lines

    def _ran_on(self, case: str) -> str:
        return ", ".join(self.results.get(case, {})) or "no device"


def _tell(link: Connection, message: tuple) -> None:
    """Answer a device; one whose process has just ended is left to the end of its pipe, which the loop reads next."""
    with suppress(OSError):
        link.send(message)


def _send(device: _Device, signum: int) -> None:
    """Stop ``device`` as the pool was stopped; one whose process already ended is left to the loop."""
    _tell(device.stops, (signum,))


def _view(output: OutputMode, cases: list[str], devices: list[str]) -> PoolView:
    if output is OutputMode.TREE:
        return Grid(cases, devices)
    if prints_lines(output):
        return Lines(output)
    return PoolView()


def _times(report: Path) -> dict[str, float]:
    """Each test case's time in an earlier report that it passed in, the mean when several devices ran it."""
    try:
        root = ElementTree.parse(report).getroot()  # nosec B314 - an earlier run's report; expat limits entity expansion
    except (OSError, ElementTree.ParseError):
        return {}
    times: dict[str, list[float]] = defaultdict(list)
    for case in root.iter("testcase"):
        # A case that failed may have ended early, so only a pass tells how long a case takes.
        if case.get("kind") == CaseKind.TEST.value and case.get("status") == EventStatus.PASS.value:
            try:
                times[case.get("name", "")].append(float(case.get("time", "0")))
            except ValueError:
                continue
    return {name: fmean(seen) for name, seen in times.items()}


def _longest_first(cases: list[str], times: dict[str, float]) -> list[str]:
    """Longest first, as LPT scheduling orders jobs; a case with no time takes the mean, as pytest-split does."""
    known = [times[case] for case in cases if case in times]
    unknown = fmean(known) if known else 0.0
    return sorted(cases, key=lambda case: times.get(case, unknown), reverse=True)


def _differs(case: str, by_device: dict[str, Event], order: list[str]) -> Optional[str]:
    """A line for a test case that passed on some devices and not on others: the bugs only some devices have."""
    passed: list[str] = []
    failed: dict[tuple[str, str], list[str]] = defaultdict(list)
    for device, result in sorted(by_device.items(), key=lambda item: order.index(item[0])):
        if result.status is EventStatus.PASS:
            passed.append(device)
        else:
            reason = " ".join(result.message.split()) + (f" [{result.code}]" if result.code else "")
            failed[(result.status.value, reason)].append(device)
    if not passed or not failed:
        return None
    others = "; ".join(f"{status} on {', '.join(devices)}: {reason}" for (status, reason), devices in failed.items())
    return f'  "{case}": PASS on {", ".join(passed)}; {others}'


def _duration(seconds: float) -> str:
    minutes, rest = divmod(round(seconds, 1), 60)
    return f"{int(minutes)}m{int(rest):02d}s" if minutes else f"{rest:.1f}s"


def run_pool(
    folder_path: str,
    on: list[str],
    split: bool = False,
    include: Optional[list[str]] = None,
    exclude: Optional[list[str]] = None,
    output: Optional[OutputMode] = None,
    use_printer: bool = True,
    runner: str = "test_runner",
    *,
    repeat: int = 1,
    checkpoint: str | None = None,
    resume: bool = False,
    replay_interrupted: bool = False,
) -> bool:
    """Run the project on each device of its devices block that ``on`` names, at once; True when nothing failed.

    With ``split`` the devices share the test cases. Each device's own run is in ``execution_output/<device>/``, and
    ``execution_output/junit_output.xml`` holds one test suite for each device."""
    args = RunnerArgs(
        folder_path=folder_path, runner=runner, use_printer=use_printer, output=output, include=include, exclude=exclude,
        repeat=repeat,
    )
    if checkpoint is None:
        return _Pool(_Project(args, on), split or repeat > 1).run()
    if not split or repeat != 1:
        raise CheckpointError("Checkpoint recovery requires split execution with no repeats.")
    project = _Project(args, on, checkpointed=True)
    check_suite(project)
    with open_checkpoint(Path(checkpoint), project, resume=resume, replay=replay_interrupted) as journal:
        return _Pool(project, split, journal).run()


def pool_main(
    folder_path: str,
    on: list[str],
    split: bool = False,
    include: Optional[list[str]] = None,
    exclude: Optional[list[str]] = None,
    output: Optional[OutputMode] = None,
    runner: str = "test_runner",
    *,
    repeat: int = 1,
    checkpoint: str | None = None,
    resume: bool = False,
    replay_interrupted: bool = False,
) -> None:
    """Entry point for ``optics execute --on``."""
    mode = output_mode_for(output, True)
    if prints_lines(mode):
        console_logs_to_stderr()
    try:
        passed = run_pool(folder_path, on, split, include, exclude, mode, runner=runner, repeat=repeat,
                          checkpoint=checkpoint, resume=resume, replay_interrupted=replay_interrupted)
    except CheckpointError as error:
        abort_with_panel([str(error)], Code.E0503.value, status=3)
    except (KeyboardInterrupt, SystemExit):
        # This process ends as stopped, its report written: one more stop would only cut its exit short, on Windows
        # with 0xC000013A.
        ignore_stops()
        raise
    if not passed:
        sys.exit(1)


def dry_run_pool_main(
    folder_path: str,
    on: list[str],
    include: Optional[list[str]] = None,
    exclude: Optional[list[str]] = None,
    output: Optional[OutputMode] = None,
    runner: str = "test_runner",
) -> None:
    """Entry point for ``optics dry_run --on``: the suite checked for each entry that ``on`` names; nothing is leased or opened."""
    mode = output_mode_for(output, True)
    if prints_lines(mode):
        console_logs_to_stderr()
    args = RunnerArgs(folder_path=folder_path, runner=runner, output=mode, include=include, exclude=exclude)
    # The devices that one entry leases share its settings, so the entry is checked once.
    entries = dict.fromkeys(_Project(args, on).entries.values())
    failed = [entry for entry in entries if not dry_run_project(args.model_copy(update={"device": entry}))]
    dry_run_note(mode)
    if failed:
        sys.exit(1)
