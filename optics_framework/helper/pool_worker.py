"""One device of a pool run, in a process of its own: the project runs as a devices run of that device alone.

Messages are tuples on one pipe, each led by an ``Ask`` from the device or an ``Answer`` from the pool. A second pipe
carries the meetings of ``Wait For Devices`` and ``Check Across Devices``, and a third the pool's stop (``_Stops``).
"""
import asyncio
import itertools
import signal
import sys
import threading
import time
from contextlib import AbstractContextManager, contextmanager, suppress
from enum import StrEnum
from multiprocessing.connection import Connection
from typing import AsyncIterator, Callable, Iterator, NamedTuple, Optional

from optics_framework.common import test_context
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.events import Event, EventSubscriber, get_event_manager
from optics_framework.common.logging_config import silence_console_logs
from optics_framework.common.models import CaseKind, State, TestCaseNode
from optics_framework.common.runner.event_stream import OutputMode
from optics_framework.common.runner.repeat_trace import TraceTarget
from optics_framework.helper.execute import (
    ExecuteRunner,
    RunnerArgs,
    TagSelectionError,
    ignore_stops,
    run_until_stopped,
    start_problem,
)


class Ask(StrEnum):
    """What a device sends: each event of its run, why it cannot start, a request for its next test case, the start of
    one, when the devices split the suite, one it hands back because it cannot run it, and each driver session it opens."""
    EVENT = "event"
    PROBLEM = "problem"
    TAKE = "take"
    BEGIN = "begin"
    GIVE_BACK = "give_back"
    SESSION = "session"


class Answer(StrEnum):
    """The pool's answer to TAKE and GIVE_BACK: run this test case, run the suite teardown and end, or end at once."""
    RUN = "run"
    DONE = "done"
    LOST = "lost"


class Assignment(NamedTuple):
    folder_path: str
    device: str
    include: Optional[list[str]]
    exclude: Optional[list[str]]
    split: bool
    # The entry of the devices block the device comes from, and the capabilities its provider granted; None when the
    # entry names the device itself or the provider keeps the entry's own capabilities.
    entry: str = ""
    capabilities: Optional[dict] = None
    leased: bool = False
    repeat: int = 1
    trace: TraceTarget | None = None
    tags: list[str] | None = None


class _Link:
    """The pipe of a device's events and questions: a driver session can open in a keyword's thread while the main
    thread sends an event, and two sends at once would mix their bytes."""

    def __init__(self, link: Connection):
        self.link = link
        self._lock = threading.Lock()

    def send(self, message: tuple) -> None:
        with self._lock:
            self.link.send(message)

    def recv(self) -> tuple:
        return self.link.recv()


class _DeviceRun(ExecuteRunner):
    stops: Optional["_Stops"] = None

    def _setup_session(self) -> None:
        # A device that cannot start is a problem of this device, which the pool reports; the run goes on.
        self._open_session()

    def connecting(self, asked: list[int]) -> AbstractContextManager[None]:
        return self.stops.connecting(asked) if self.stops is not None else super().connecting(asked)

    def cleanup(self) -> None:
        # Stop taking pool stops before tearing down the session, so a late stop or EOF cannot cut cleanup short.
        if self.stops is not None:
            self.stops.finish()
        super().cleanup()


class _Stops:
    """Stop this device when the pool asks, over a pipe of its own, or when the pool is gone.

    A thread waits on the pipe and stops the main thread with a real signal, which wakes a keyword's sleep, a driver's
    socket read or the wait for the pool's answer, as a stop from the terminal does. ``_thread.interrupt_main`` only
    marks the handler as due, so it would run when the blocking call returns. On Windows, only SIGINT wakes a wait of
    the main thread, so a stop there is SIGINT whatever stopped the pool; the pool's exit code keeps the real signal.

    A pipe that closes while the device runs means the pool ended without a stop, so the device stops as SIGTERM stops
    it. A stop waits until the device runs (its first event), as the pool's does: one still connecting gets it then.
    The pool sends a connecting device only its second stop, and that one ends the connect at once."""

    def __init__(self, link: Connection):
        self.link = link
        self.main = threading.get_ident()
        self._state = threading.Condition()
        self._running = self._ended = False
        self._asked: Optional[list[int]] = None

    def start(self) -> None:
        threading.Thread(target=self._wait, name="pool stops", daemon=True).start()

    @contextmanager
    def connecting(self, asked: list[int]) -> Iterator[None]:
        with self._state:
            self._asked = asked
            self._state.notify_all()
        try:
            yield
        finally:
            with self._state:
                self._asked = None

    def began(self) -> None:
        with self._state:
            self._running = True
            self._state.notify_all()

    def finish(self) -> None:
        with self._state:
            self._ended = True
            ignore_stops()
            self._state.notify_all()

    def _wait(self) -> None:
        try:
            (signum,) = self.link.recv()
            gone = False
        except (EOFError, OSError):
            signum, gone = signal.SIGTERM, True
        with self._state:
            # The pool being gone is no second stop, so it never cuts a connect short.
            self._state.wait_for(lambda: self._ended or self._running or (self._asked is not None and not gone))
            if self._ended:
                return
            if self._asked is not None and not self._running:
                # The connect counts this stop as its second: the pool held the first.
                self._asked.append(signum)
            if sys.platform == "win32":
                signal.raise_signal(signal.SIGINT)
            else:
                signal.pthread_kill(self.main, signum)


class _Forward(EventSubscriber):
    def __init__(self, link: _Link, stops: _Stops):
        self.link, self.stops = link, stops
        self.pool_gone = False

    async def on_event(self, event: Event) -> None:
        self.stops.began()
        if self.pool_gone:
            return
        try:
            self.link.send((Ask.EVENT, event.model_dump(mode="json")))
        except OSError:
            # The pool ended: the stop pipe closed with it, and the device stops, ends its session and writes its report.
            self.pool_gone = True


class PulledCases:
    """The test cases of one device of a pool run, each asked for when the one before is done.

    Its suite setup, each test case the pool hands it with that case's own setup and teardown, then its suite
    teardown. A device that gets no test case opens no suite, and one the pool has lost runs no teardown. With
    ``hands_back``, as when the devices share the suite, a case whose first step the guard skipped goes back to the
    pool for another device, and this device takes no more."""

    def __init__(self, queue: Optional[TestCaseNode], link: _Link, hands_back: bool):
        self.link, self.hands_back = link, hands_back
        # The test case whose steps run now; None in the suite setup and teardown.
        self.case: Optional[str] = None
        self.suite_setup: list[TestCaseNode] = []
        self.suite_teardown: list[TestCaseNode] = []
        self.units: dict[str, list[TestCaseNode]] = {}
        setup: list[TestCaseNode] = []
        node, test = queue, ""
        while node:
            match node.kind:
                case CaseKind.SUITE_SETUP:
                    self.suite_setup.append(node)
                case CaseKind.SUITE_TEARDOWN:
                    self.suite_teardown.append(node)
                case CaseKind.SETUP:
                    setup = [node]
                case CaseKind.TEST:
                    test, self.units[node.name], setup = node.name, [*setup, node], []
                case CaseKind.TEARDOWN:
                    self.units[test].append(node)
            node = node.next

    async def __aiter__(self) -> AsyncIterator[TestCaseNode]:
        answer = await self._ask(Ask.TAKE)
        if answer[0] is not Answer.RUN:
            return
        for node in self.suite_setup:
            yield node
        while answer[0] is Answer.RUN:
            unit = self.units[answer[1]]
            self.link.send((Ask.BEGIN, answer[1]))
            self.case = answer[1]
            for node in unit:
                yield node
            self.case = None
            # The guard skipped its first step: a failed suite setup or a popup stopped this device for good.
            stopped = self.hands_back and unit[0].state is State.SKIPPED
            answer = await self._ask(Ask.GIVE_BACK, answer[1]) if stopped else await self._ask(Ask.TAKE)
        if answer[0] is Answer.DONE:
            for node in self.suite_teardown:
                yield node

    async def _ask(self, *message: str) -> tuple[Answer, ...]:
        self.link.send(message)
        return await asyncio.to_thread(self.link.recv)


class _MeetingChannel:
    """Drains a worker's meeting pipe on a daemon thread so abandoned meeting answers never block the pool."""

    def __init__(self, link: Connection) -> None:
        self.link = link
        self._ready = threading.Condition()
        self._waiting: set[int] = set()
        self._answers: dict[int, Optional[dict[str, Optional[str]]]] = {}
        self._closed = False
        threading.Thread(target=self._drain, name="optics meeting reader", daemon=True).start()

    def _drain(self) -> None:
        try:
            while True:
                answered, values = self.link.recv()
                with self._ready:
                    if answered in self._waiting:
                        self._answers[answered] = values
                        self._ready.notify_all()
        except (EOFError, OSError):
            with self._ready:
                self._closed = True
                self._ready.notify_all()

    def exchange(self, number: int, payload: tuple, point: str, timeout_s: float) -> dict[str, Optional[str]]:
        with self._ready:
            self._waiting.add(number)
        self.link.send(payload)
        deadline = time.monotonic() + timeout_s
        with self._ready:
            try:
                while number not in self._answers and not self._closed:
                    left = deadline - time.monotonic()
                    if left <= 0:
                        break
                    self._ready.wait(timeout=left)
                if number in self._answers:
                    return self._unwrap(self._answers.pop(number))
            finally:
                self._waiting.discard(number)
                self._answers.pop(number, None)
        raise OpticsError(Code.E0401, message=f"The other devices did not reach '{point}' within {timeout_s:g} s.")

    @staticmethod
    def _unwrap(values: Optional[dict[str, Optional[str]]]) -> dict[str, Optional[str]]:
        if values is None:
            raise OpticsError(Code.E0401, message="A cross-device meeting needs all selected leases admitted. "
                              "Select fewer devices or free provider capacity before the run.")
        return values


def _meeting(link: Connection, cases: PulledCases) -> Callable[[str, Optional[str], float], dict[str, Optional[str]]]:
    """Meet the other devices at a point over a pipe of its own, so a keyword's thread never shares the events' pipe."""
    numbers = itertools.count()
    channel = _MeetingChannel(link)

    def meet(point: str, value: Optional[str], timeout_s: float) -> dict[str, Optional[str]]:
        number = next(numbers)
        return channel.exchange(number, (number, cases.case, point, value), point, timeout_s)
    return meet


def _session_opened(link: _Link) -> Callable[[str], None]:
    """Tell the pool each driver session this device opens, so it can end one this process leaves open."""
    def opened(session_id: str) -> None:
        try:
            link.send((Ask.SESSION, session_id))
        except OSError:
            # The pool ended; this process ends its sessions itself.
            pass
    return opened


def _report_problem(link: _Link, lines: list[str], code: str) -> None:
    """Tell the pool why this device cannot start. A pool that died has no one to tell, and the device still writes its
    report and ends what it started."""
    with suppress(OSError):
        link.send((Ask.PROBLEM, lines, code))


def work(pipe: Connection, meeting: Connection, stop_link: Connection, assignment: Assignment) -> None:
    """The body of a device's process."""
    silence_console_logs()
    link = _Link(pipe)
    if assignment.leased:
        test_context.driver_session_opened.set(_session_opened(link))
    args = RunnerArgs(
        folder_path=assignment.folder_path, output=OutputMode.NONE,
        include=assignment.include, exclude=assignment.exclude, device=assignment.device, repeat=assignment.repeat,
        leased_from=assignment.entry if assignment.leased else None, leased_capabilities=assignment.capabilities,
        tags=assignment.tags,
    )
    try:
        runner = _DeviceRun(args)
    except TagSelectionError as error:
        _report_problem(link, [str(error)], Code.E0702.value)
        return
    except OpticsError as error:
        _report_problem(link, [error.summary], error.code.value)
        return
    stops = _Stops(stop_link)
    runner.stops = stops
    stops.start()
    if assignment.trace is not None:
        runner.observe_repeats(assignment.trace)
    problem = start_problem(runner, assignment.folder_path)
    if problem is not None:
        _report_problem(link, problem.lines, problem.code)
        if not assignment.split:
            runner.report_no_start(problem)
        runner.cleanup()
        return
    get_event_manager(runner.session_id).subscribe("device_pool", _Forward(link, stops))
    cases = PulledCases(runner.execution_queue, link, hands_back=assignment.split)
    runner.cases = cases
    test_context.devices_meeting.set(_meeting(meeting, cases))
    try:
        run_until_stopped(runner.execute())
    except KeyboardInterrupt:
        # The device's run ended its sessions and wrote its report; the pool reports the stop.
        pass
    finally:
        stops.finish()
