from optics_framework.common.events import EntityType, EventSubscriber, Event, EventStatus, get_event_manager
import copy
import json
import re
import xml.etree.ElementTree as ET #nosec B405
from pathlib import Path
from typing import List, Dict, NamedTuple, Optional
import time
from datetime import datetime
import threading
from optics_framework.common.logging_config import (
    internal_logger, execution_logger, mask_secrets, mask_secret_values, on_shutdown,
)
from optics_framework.common import locator_health
from optics_framework.common.config_handler import Config
from optics_framework.common.error import Code
from optics_framework.common.error_detection import (
    ON_SCREEN_ERROR_CASE,
    describe_detected_error,
    is_incomplete_error_check_case,
)
from optics_framework.common.models import CaseKind, TestCaseNode


class JUnitHandlerRegistry:
    """Registry for managing session-scoped JUnit handlers."""

    def __init__(self):
        self._handlers: Dict[str, "JUnitEventHandler"] = {}
        self._lock = threading.Lock()

    def setup_junit_for_session(self, session_id: str, config: Config) -> None:
        """Setup JUnit logging for a specific session."""
        with self._lock:
            # Cleanup existing handler for this session if it exists
            if session_id in self._handlers:
                self._handlers[session_id].close()
                del self._handlers[session_id]

            # Create session-specific output path
            junit_path = self._get_session_junit_path(session_id, config)
            json_log_path = self._get_json_log_path(config)
            handler = JUnitEventHandler(junit_path, json_output_path=json_log_path, suite_name=suite_name(config))

            # Subscribe to session-specific EventManager
            event_manager = get_event_manager(session_id)
            event_manager.subscribe("junit", handler)

            self._handlers[session_id] = handler
            internal_logger.debug(f"Setup JUnit handler for session {session_id}: {junit_path}")
            internal_logger.debug(f"Session {session_id} EventManager has {len(event_manager.subscribers)} subscribers: {list(event_manager.subscribers.keys())}")

    def _get_session_junit_path(self, session_id: str, config: Config) -> Path:
        """Generate the canonical JUnit XML output path.

        Falls back to a session-suffixed name when another active handler
        already owns the canonical file in the same output directory, so
        concurrent sessions never clobber each other's report.
        """
        log_dir = Path(config.execution_output_path or (Path.cwd() / "logs"))
        junit_path = log_dir / "junit_output.xml"
        for other_id, handler in self._handlers.items():
            if other_id != session_id and handler.output_path == junit_path:
                return log_dir / f"junit_output_{session_id}.xml"
        return junit_path

    def _get_json_log_path(self, config: Config) -> Optional[Path]:
        """Generate the JSON event log output path, or None when json_log is disabled."""
        if not getattr(config, 'json_log', False):
            return None
        custom_path = getattr(config, 'json_path', None)
        if custom_path:
            return Path(custom_path).expanduser()
        log_dir = config.execution_output_path or (Path.cwd() / "logs")
        return Path(log_dir) / "logs.json"

    def cleanup_session(self, session_id: str) -> None:
        """Cleanup JUnit handler for a specific session."""
        with self._lock:
            if session_id in self._handlers:
                self._handlers[session_id].close()
                del self._handlers[session_id]
                internal_logger.debug(f"Cleaned up JUnit handler for session {session_id}")

    def get_handler(self, session_id: str) -> Optional["JUnitEventHandler"]:
        """Get the JUnit handler for a specific session."""
        with self._lock:
            return self._handlers.get(session_id)

    def get_active_sessions(self) -> List[str]:
        """Get list of sessions with active JUnit handlers."""
        with self._lock:
            return list(self._handlers.keys())

    def close_all(self) -> None:
        """Close every session's handler, so each report is written before the process ends."""
        for session_id in self.get_active_sessions():
            handler = self.get_handler(session_id)
            if handler:
                handler.close()
                internal_logger.debug(f"Flushed JUnit handler for session {session_id}")

_junit_handler_registry = JUnitHandlerRegistry()
on_shutdown(_junit_handler_registry.close_all)

def setup_junit(session_id: str, config: Config) -> None:
    """Setup JUnit logging for a specific session."""
    _junit_handler_registry.setup_junit_for_session(session_id, config)

def cleanup_junit(session_id: str) -> None:
    """Cleanup JUnit handler for a specific session."""
    _junit_handler_registry.cleanup_session(session_id)

def get_junit_handler_registry() -> JUnitHandlerRegistry:
    """Get the global JUnitHandlerRegistry instance."""
    return _junit_handler_registry


_MASKED_EVENT_FIELDS = ("message", "args", "logs")


class PlannedModule(NamedTuple):
    name: str
    keywords: List[str]
    device: Optional[str] = None


# A test case's modules in order, each with its keywords in order.
CasePlan = List[PlannedModule]


class PlannedCase(NamedTuple):
    name: str
    kind: str
    steps: CasePlan
    repeat: dict[str, str] | None = None


def suite_name(config: Config) -> str | None:
    """The project's name, else its folder's name; names the test suite and each test case's class."""
    if config.name:
        return config.name
    if not config.project_path:
        return None
    return Path(config.project_path).resolve().name or None


def _iso_time(epoch: float) -> str:
    return datetime.fromtimestamp(epoch).astimezone().isoformat(timespec="milliseconds")


def _robot_time(epoch: float) -> str:
    return datetime.fromtimestamp(epoch).strftime("%Y%m%d %H:%M:%S.%f")[:-3]


def _device(device: str | None) -> Dict[str, str]:
    return {"device": device} if device else {}


def _moved_from(device: str | None) -> Dict[str, str]:
    return {"moved_from": device} if device else {}


def _set_step_result(element: ET.Element, event: Event) -> None:
    """Write a module or keyword event's status, failure message and times onto its ``kw`` element."""
    element.set("status", event.status.value)
    if event.status in (EventStatus.FAIL, EventStatus.ERROR):
        if event.message:
            element.set("message", event.message)
        if event.code:
            element.set("code", event.code)
    if event.start_time:
        element.set("starttime", _robot_time(event.start_time))
    if event.end_time:
        element.set("endtime", _robot_time(event.end_time))
    if event.elapsed:
        element.set("elapsed", f"{event.elapsed:.2f}")


def _add_heal(element: ET.Element, event: Event) -> None:
    """Mark a keyword that AI self-heal completed, with the summary and the steps that did it."""
    if not event.extra or event.extra.get("healed") != "true":
        return
    element.set("healed", "true")
    heal = ET.SubElement(element, "heal", summary=event.extra.get("heal_summary", ""))
    for step in json.loads(event.extra.get("heal_steps") or "[]"):
        step_element = ET.SubElement(heal, "step", keyword=str(step.get("keyword", "")))
        for param in step.get("params", []):
            ET.SubElement(step_element, "arg").text = str(param)


def _add_warning(element: ET.Element, event: Event) -> None:
    """Note what a dry run found on a step that passed, which fails a run only when the run reaches it."""
    if event.extra and event.extra.get("warning"):
        ET.SubElement(element, "warning").text = event.extra["warning"]


def _add_fallback(element: ET.Element, event: Event) -> None:
    """Mark a keyword that passed on a later value of an element, with the values that missed and the seconds each took."""
    rescues = locator_health.rescues(event.extra)
    if not rescues:
        return
    element.set("fallback", "true")
    for rescue in rescues:
        named = {"element": rescue["element"]} if rescue["element"] else {}
        passed = ET.SubElement(
            element, "fallback", **named, locator=rescue["locator"], position=str(rescue["position"]), of=str(rescue["of"]))
        for miss in rescue["missed"]:
            ET.SubElement(
                passed, "missed", locator=miss["locator"], position=str(miss["position"]), code=miss["code"], time=f"{miss['seconds']:.3f}")


def _add_lookups(element: ET.Element, event: Event) -> None:
    """List the seconds a keyword spent in each locate strategy, so a slow step shows where it waited."""
    if not event.extra or "lookup_times" not in event.extra:
        return
    for strategy, seconds in json.loads(event.extra["lookup_times"]).items():
        ET.SubElement(element, "lookup", strategy=strategy, time=f"{seconds:.3f}")


class JUnitEventHandler(EventSubscriber):
    def __init__(
        self, output_path: Path, json_output_path: Optional[Path] = None, suite_name: str | None = None, per_device: bool = False,
    ):
        """With ``per_device``, each session id is a device of a pool run, and its test suite is named after it."""
        self.output_path = output_path
        self.json_output_path = json_output_path
        self.suite_name = suite_name
        self.per_device = per_device
        self.testsuites = ET.Element("testsuites")
        self.session_suites: Dict[str, ET.Element] = {}
        self.testcase_cases: Dict[str, ET.Element] = {}
        self.start_times: Dict[str, float] = {}
        self.module_elements: Dict[str, ET.Element] = {}
        self.active_keyword_elements: Dict[str, ET.Element] = {}  # Per keyword_id for update during execution
        self.json_events: List[Dict] = []
        self.run_plans: Dict[str, List[PlannedCase]] = {}
        self.started_names: Dict[str, set[str]] = {}
        self.start_errors: Dict[str, tuple[str, str]] = {}

        internal_logger.debug(f"Initialized JUnitEventHandler with output: {self.output_path}")

    def plan_run(
        self, session_id: str, plan: List[PlannedCase], start_error: str | None = None, start_code: str = "",
    ) -> None:
        """Give the test cases the run will start, so the report lists every step and test case that never ran.

        With ``start_error`` the run could not start: each test case is reported as an error with that message and code.
        """
        self.run_plans[session_id] = list(plan)
        # In plan order, so the report lists its suites the same way on every run.
        self._session_suite(session_id)
        if start_error:
            self.start_errors[session_id] = (start_error, start_code)

    async def on_event(self, event: Event) -> None:
        internal_logger.debug(
            f"JUnitEventHandler received event: {event.model_dump()}")
        self.json_events.append(event.model_dump())
        session_id = event.extra.get("session_id") if event.extra else None
        if not session_id and event.entity_type == EntityType.TEST_CASE:
            internal_logger.warning(
                f"Test case event missing session_id: {event.model_dump()}")
            execution_logger.warning(
                f"Test case event missing session_id: {event.model_dump()}")
            return

        if event.entity_type == EntityType.TEST_CASE:
            if session_id is None:
                return
            self._handle_test_case_event(event, self._session_suite(session_id), session_id)
        elif event.entity_type == EntityType.MODULE:
            self._handle_module_event(event)
        elif event.entity_type == EntityType.KEYWORD:
            self._handle_keyword_event(event)

    def _session_suite(self, session_id: str) -> ET.Element:
        session_suite = self.session_suites.get(session_id)
        if session_suite is None:
            session_suite = ET.SubElement(
                self.testsuites, "testsuite",
                name=self._classname(session_id), id=session_id, **self._device_of(session_id),
                tests="0", failures="0", errors="0", skipped="0", time="0"
            )
            self.session_suites[session_id] = session_suite
        return session_suite

    def _classname(self, session_id: str) -> str:
        if self._device_of(session_id):
            return f"{self.suite_name} on {session_id}"
        return self.suite_name or f"session_{session_id}"

    def _device_of(self, session_id: str) -> Dict[str, str]:
        # A pool run's test cases that no device took sit in a suite with no device.
        return _device(session_id) if self.per_device else {}

    def _handle_test_case_event(self, event: Event, session_suite: ET.Element, session_id: str) -> None:
        event_time = getattr(event, 'timestamp', time.time())
        internal_logger.debug(
            f"Handling test_case event: id={event.entity_id}, status={event.status}, timestamp={event_time}")
        if event.status == EventStatus.NOT_RUN and event.entity_id not in self.testcase_cases:
            self.started_names.setdefault(session_id, set()).add(event.name)
            planned = self._planned(session_id, event.name)
            repeat = _repeat(event)
            if repeat and planned.repeat is None:
                planned = planned._replace(kind=event.extra.get("kind", ""), repeat=repeat)
            self._add_not_run(session_suite, session_id, planned, event.message)
        elif event.status == EventStatus.RUNNING:
            timestamp = _iso_time(event.start_time or event_time)
            session_suite.attrib.setdefault("timestamp", timestamp)
            testcase = ET.SubElement(
                session_suite, "testcase",
                name=event.name, id=event.entity_id, classname=self._classname(session_id),
                **_kind(event.extra.get("kind")), **_moved_from(event.extra.get("moved_from")), time="0", timestamp=timestamp,
                **_repeat(event),
            )
            self.testcase_cases[event.entity_id] = testcase
            self.start_times[event.entity_id] = event_time
            self.started_names.setdefault(session_id, set()).add(event.name)
            session_suite.set("tests", str(
                int(session_suite.get("tests", "0")) + 1))
            internal_logger.debug(
                f"Created testcase: id={event.entity_id}, start_time={event_time}")
        elif event.entity_id in self.testcase_cases:
            testcase = self.testcase_cases[event.entity_id]
            elapsed = event_time - self.start_times.get(event.entity_id, event_time)
            testcase.set("time", f"{elapsed:.2f}")
            _add_not_run_steps(testcase, self._planned(session_id, event.name).steps)
            self._update_testcase_status(testcase, event, session_suite)

            total_time = float(session_suite.get("time", "0")) + elapsed
            session_suite.set("time", f"{total_time:.2f}")

            # cleanup
            del self.testcase_cases[event.entity_id]
            del self.start_times[event.entity_id]

    def _handle_module_event(self, event: Event) -> None:
        testcase = self.testcase_cases.get(event.parent_id or "")
        if testcase is None:
            return
        if event.status in (EventStatus.RUNNING, EventStatus.NOT_RUN):
            self.module_elements[event.entity_id] = ET.SubElement(
                testcase, "kw", name=event.name, type="setup", **_device(event.extra.get("device")))
        module_kw = self.module_elements.get(event.entity_id)
        if module_kw is not None:
            _set_step_result(module_kw, event)

    def _handle_keyword_event(self, event: Event) -> None:
        module_kw = self.module_elements.get(event.parent_id or "")
        if module_kw is None:
            return  # Module not active yet

        kw_element = self.active_keyword_elements.pop(event.entity_id, None)
        if kw_element is None:
            kw_element = ET.SubElement(module_kw, "kw", name=event.name, **_device(event.extra.get("device")))
        if event.status == EventStatus.RUNNING:
            self.active_keyword_elements[event.entity_id] = kw_element
        _set_step_result(kw_element, event)
        _add_heal(kw_element, event)
        _add_warning(kw_element, event)
        _add_fallback(kw_element, event)
        _add_lookups(kw_element, event)

        if event.args:
            args_element = ET.SubElement(kw_element, "arguments")
            for arg in event.args:
                ET.SubElement(args_element, "arg").text = str(arg)

        if event.logs:
            internal_logger.debug(f"Keyword {event.name} has logs: {event.logs}")
            for message in event.logs:
                ET.SubElement(kw_element, "log").text = message

    def _update_testcase_status(self, testcase: ET.Element, event: Event, testsuite: ET.Element) -> None:
        testcase.set("status", event.status.value)
        device = event.extra.get("device")
        named = {**({"code": event.code} if event.code else {}), **_device(device)}
        body = "\n".join(part for part in (event.message, event.extra.get("hint"), device and f"Device: {device}") if part)
        if event.status == EventStatus.FAIL:
            failure = ET.SubElement(
                testcase, "failure", message=event.message, type="Failure", **named)
            failure.text = body
            testsuite.set("failures", str(
                int(testsuite.get("failures", "0")) + 1))
        elif event.status == EventStatus.ERROR:
            error = ET.SubElement(
                testcase, "error", message=event.message, type="Error", **named)
            error.text = body
            testsuite.set("errors", str(int(testsuite.get("errors", "0")) + 1))
        elif event.status == EventStatus.SKIPPED:
            ET.SubElement(testcase, "skipped")
            testsuite.set("skipped", str(
                int(testsuite.get("skipped", "0")) + 1))

    def add_detected_errors(self, session_id: str, detected: list) -> None:
        """Insert a synthetic testcase with <failure> elements for detected on-screen errors.

        Using a real testcase (rather than <properties>) means standard CI tools
        (Jenkins, GitLab CI, GitHub Actions) will surface the failures and mark
        the build accordingly.

        The run's test-case events may still be queued when this is called, so
        the session suite is created here if needed and those events attach to
        it once they are processed.
        """
        if not detected:
            return
        session_suite = self._session_suite(session_id)
        testcase = ET.SubElement(
            session_suite, "testcase",
            name=ON_SCREEN_ERROR_CASE,
            classname=self._classname(session_id),
            kind=CaseKind.TEST.value,
            time="0",
            status=EventStatus.FAIL.value,
        )
        for err in detected:
            msg = describe_detected_error(err)
            failure = ET.SubElement(
                testcase, "failure", message=msg, type="OnScreenError", code=err["error_code"], **_device(err.get("device")))
            failure.text = msg
        session_suite.set("tests", str(int(session_suite.get("tests", "0")) + 1))
        session_suite.set("failures", str(int(session_suite.get("failures", "0")) + len(detected)))

    def _flush_json(self):
        if self.json_output_path is None:
            return
        try:
            self.json_output_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.json_output_path, "w", encoding="utf-8") as f:
                f.write(json.dumps([_masked_event(event) for event in self.json_events], indent=2))
        except Exception as e:
            internal_logger.error(f"Failed to flush JSON events: {str(e)}")

    def flush(self):
        try:
            internal_logger.debug(f"Flushing Robot-style XML to {self.output_path}")
            self.output_path.parent.mkdir(parents=True, exist_ok=True)

            # One walk applies the clean-up sequence per string (mask around each stage, since
            # removing colour codes, joining surrogate pairs or replacing what XML cannot hold
            # can each turn text into a secret) instead of five whole-tree passes.
            _clean_tree(self.testsuites)
            report = copy.deepcopy(self.testsuites)
            ET.indent(report, space="  ")
            # ElementTree escapes tabs, newlines and carriage returns in attributes but leaves a carriage return raw in
            # text, which XML parsing would read back as a newline.
            pretty_xml = ET.tostring(report, encoding="unicode", xml_declaration=True).replace("\r", "&#13;")

            with open(self.output_path, "w", encoding="utf-8") as f:
                f.write(pretty_xml)
        except Exception as e:
            internal_logger.error(f"Failed to flush Robot-style XML: {str(e)}")
        self._flush_json()

    def close(self):
        self._mark_unfinished()
        self._move_detection_last()
        self.flush()

    def _move_detection_last(self) -> None:
        """Put the on-screen error test cases after the test cases, which may still have been queued when they were added."""
        for suite in self.session_suites.values():
            for testcase in suite.findall("testcase"):
                name = testcase.get("name", "")
                if name == ON_SCREEN_ERROR_CASE or is_incomplete_error_check_case(name):
                    suite.remove(testcase)
                    suite.append(testcase)

    def _mark_unfinished(self) -> None:
        for session_id, suite in self.session_suites.items():
            for testcase in suite.findall("testcase"):
                if testcase.get("id", "") in self.testcase_cases:
                    self._end_with_error(testcase, suite, session_id)
        for session_id, plan in self.run_plans.items():
            self._add_never_started(session_id, plan)
        self.run_plans.clear()
        self.start_errors.clear()

    def _end_with_error(self, testcase: ET.Element, suite: ET.Element, session_id: str) -> None:
        """Give an error to a test case that started but has no result."""
        running = [kw for kw in testcase.iter("kw") if kw.get("status") == EventStatus.RUNNING.value]
        for kw in running:
            kw.set("status", EventStatus.ERROR.value)
            kw.set("code", Code.E0706.value)
        unfinished = Event(
            entity_type=EntityType.TEST_CASE, entity_id=testcase.get("id", ""), name=testcase.get("name", ""),
            status=EventStatus.ERROR, message="The run ended before this test case reported a result.", code=Code.E0706,
            extra=_device(running[-1].get("device") if running else None),
        )
        self._handle_test_case_event(unfinished, suite, session_id)

    def _add_never_started(self, session_id: str, plan: List[PlannedCase]) -> None:
        started = self.started_names.get(session_id, set())
        for case in plan:
            if case.name not in started:
                self._add_not_run(self._session_suite(session_id), session_id, case)

    def _planned(self, session_id: str, name: str) -> PlannedCase:
        return next((case for case in self.run_plans.get(session_id, []) if case.name == name), PlannedCase(name, "", []))

    def _add_not_run(self, suite: ET.Element, session_id: str, case: PlannedCase, reason: str = "") -> None:
        start_error = self.start_errors.get(session_id)
        status = EventStatus.ERROR if start_error else EventStatus.NOT_RUN
        testcase = ET.SubElement(
            suite, "testcase", name=case.name, classname=self._classname(session_id), **_kind(case.kind),
            time="0", status=status.value, **(case.repeat or {}),
        )
        _add_not_run_steps(testcase, case.steps)
        if start_error:
            message, code = start_error
            ET.SubElement(testcase, "error", message=message, type="Error", **({"code": code} if code else {})).text = message
            suite.set("errors", str(int(suite.get("errors", "0")) + 1))
        else:
            ET.SubElement(testcase, "skipped", message=reason or "The run ended before this test case started.")
            suite.set("skipped", str(int(suite.get("skipped", "0")) + 1))
        suite.set("tests", str(int(suite.get("tests", "0")) + 1))


def run_plan(test_cases: Optional[TestCaseNode]) -> List[PlannedCase]:
    """The test cases of an execution queue, each with its modules and their keywords, in run order."""
    plan = []
    case = test_cases
    while case:
        modules = []
        module = case.modules_head
        while module:
            keywords = []
            keyword = module.keywords_head
            while keyword:
                keywords.append(keyword.name)
                keyword = keyword.next
            modules.append(PlannedModule(module.name, keywords, module.device))
            module = module.next
        plan.append(PlannedCase(case.name, case.kind.value, modules, case.repeat_attributes()))
        case = case.next
    return plan


def _kind(kind: str | None) -> Dict[str, str]:
    return {"kind": kind} if kind else {}


def _repeat(event: Event) -> dict[str, str]:
    return {key: event.extra[key] for key in ("logical_case", "repeat_index") if key in event.extra}


def _add_not_run_steps(testcase: ET.Element, case_plan: CasePlan) -> None:
    """Add the planned modules and keywords a test case did not reach, after the ones it ran, as NOT_RUN."""
    ran = testcase.findall("kw")
    if ran and len(ran) <= len(case_plan):
        last, planned = ran[-1], case_plan[len(ran) - 1]
        for keyword in planned.keywords[len(last.findall("kw")):]:
            ET.SubElement(last, "kw", name=keyword, **_device(planned.device), status=EventStatus.NOT_RUN.value)
    for module in case_plan[len(ran):]:
        module_kw = ET.SubElement(testcase, "kw", name=module.name, type="setup", **_device(module.device), status=EventStatus.NOT_RUN.value)
        for keyword in module.keywords:
            ET.SubElement(module_kw, "kw", name=keyword, **_device(module.device), status=EventStatus.NOT_RUN.value)


_MASKED_ATTRIBUTES = ("message", "summary", "locator")


def _clean_tree(root: ET.Element) -> None:
    """One walk applying mask → readable → mask → XML-safety → mask to the report's strings.

    Masking covers text, messages, heal summaries and fallback locators, but not names, ids
    and times; tails and the remaining attributes get only the readable/XML stages, exactly
    as the separate mask/map passes applied them. Each string is independent, so fusing the
    stages per string yields the same result as the five whole-tree passes did.
    """
    for element in root.iter():
        if element.text:
            element.text = _clean_text(element.text, masked=True)
        if element.tail:
            element.tail = _clean_text(element.tail, masked=False)
        for key, value in list(element.attrib.items()):
            element.set(key, _clean_text(value, masked=key in _MASKED_ATTRIBUTES))


def _clean_text(text: str, *, masked: bool) -> str:
    # Every masking stage runs unconditionally: masking is not idempotent (masking one
    # secret can form another, e.g. "alpha" -> "****beta"), so skipping a re-mask on
    # unchanged text would leak the formed secret.
    if masked:
        text = mask_secrets(text)
    text = _readable(text)
    if masked:
        text = mask_secrets(text)
    text = _xml_chars(text)
    return mask_secrets(text) if masked else text


_TERMINAL_COLOUR = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_NOT_XML = dict.fromkeys(
    [*range(0x09), 0x0B, 0x0C, *range(0x0E, 0x20), *range(0xD800, 0xE000), 0xFFFE, 0xFFFF], "\ufffd"
)


_SURROGATES = re.compile(r"[\ud800-\udfff]")


def _readable(text: str) -> str:
    """The text without colour codes, with each surrogate pair joined into the character it encodes."""
    if "\x1b" not in text and _SURROGATES.search(text) is None:
        return text
    joined = text.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "surrogatepass")
    return _TERMINAL_COLOUR.sub("", joined)


def _xml_chars(text: str) -> str:
    """Each character XML 1.0 cannot hold shown as U+FFFD; one of them would leave the whole report unwritten."""
    return text.translate(_NOT_XML)


def _masked_event(event: dict) -> dict:
    return {**event, **{field: mask_secret_values(event[field]) for field in _MASKED_EVENT_FIELDS if field in event}}
