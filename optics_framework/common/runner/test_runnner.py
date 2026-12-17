import json
import re
import os
import time
import uuid
import asyncio
import contextlib
import contextvars
import tempfile
import threading
import shutil
import sys
import logging
from collections import Counter
from concurrent.futures import CancelledError, Future, ThreadPoolExecutor
from types import SimpleNamespace
from typing import Any, AsyncIterable, AsyncIterator, Callable, Dict, List, NoReturn, Optional
import pytest
from optics_framework.api.flow_control import StepFailed
from optics_framework.common.session_manager import Session
from optics_framework.common.error import ERROR_REGISTRY, OpticsError, Code, explain, undefined_element
from optics_framework.common.runner.keyword_register import keyword_not_found, suggest_keyword
from optics_framework.common.config_handler import Config
from optics_framework.common.logging_config import (
    SENSITIVE_PREFIX,
    mask_secret_values,
    mask_secrets,
    use_secrets,
    internal_logger,
    execution_logger,
    LogCaptureBuffer,
)
from optics_framework.common import test_context
from optics_framework.common.runner.printers import (
    IResultPrinter,
    TestCaseResult,
    KeywordResult,
    ModuleResult,
    NullResultPrinter,
)
from optics_framework.common.models import (
    CaseKind,
    TestCaseNode,
    ModuleNode,
    ModuleData,
    KeywordNode,
    ElementData,
    State,
    Node,
    ApiData,
)
from optics_framework.common.events import (
    EntityType,
    EventStatus,
    Event,
)
from optics_framework.common.runner.step_params import (
    bind_params, check_dry_run_args, defined_variables, dry_run_args, dry_run_candidates, dry_run_module, dry_run_names, dry_run_placeholder,
    dry_run_value, names_a_step_may_define, names_only_the_run_knows, refuse_store_as_without_value, split_params_by_signature, step_arguments,
    step_candidates, undefined_names,
)
from optics_framework.common.ai_self_heal import HealRecord
from optics_framework.common.popup_guard import PopupRun, Verdict
from optics_framework.common.runner.run_trajectory import RunTrajectory, StepRun
from optics_framework.common.screen_snapshot import read_screen
from optics_framework.common.strategies import StrategyManager
from optics_framework.common import fallback, keyword_outcome, locator_health, utils
from optics_framework.common.Junit_eventhandler import get_junit_handler_registry, run_plan
from optics_framework.common.session_liveness import is_dead_session_error
from optics_framework.common.error_detection import (
    ON_SCREEN_ERROR_CASE,
    ON_SCREEN_ERROR_CHECK_INCOMPLETE_CASE,
    describe_detected_error,
    detect_errors_in_text,
)


class Runner:
    test_case: TestCaseNode
    result_printer: IResultPrinter
    keyword_map: Dict[str, Callable[..., Any]]
    apis: ApiData
    elements: ElementData
    session: Session
    screen: Session
    config: Config
    _devices: dict[str, tuple[Session, dict[str, Callable[..., Any]]]]
    _device: Optional[str] = None
    _case_start_error: str | None = None
    _case_scope_devices: set[str] | None = None

    def _start_case_scope(self, node: TestCaseNode, dry_run: bool) -> bool:
        if dry_run or not self.config.case_isolation or not node.starts_case_scope:
            return True
        self._case_start_error = None
        self._case_scope_devices = self._devices_for_case_scope(node) if self._devices else None
        try:
            with test_context.case_start_guard.get()():
                self.session.start_isolated_case(self._case_scope_devices)
        except OpticsError as error:
            self._case_start_error = explain(error).summary
            self._note_failure(self._case_start_error, error.code, EventStatus.ERROR)
            self._last_failure_device = (error.meta or {}).get("device")
            return False
        return True

    @staticmethod
    def _devices_for_case_scope(node: TestCaseNode) -> set[str]:
        """Collect the devices used by the case and both of its hooks."""
        devices: set[str] = set()
        current: TestCaseNode | None = node
        while current is not None:
            module = current.modules_head
            while module is not None:
                if module.device is not None:
                    devices.add(module.device)
                module = module.next
            current = current.next
            if current is not None and current.starts_case_scope:
                break
        return devices

    def _case_start_skip(self, kind: CaseKind) -> str | None:
        if kind is CaseKind.TEARDOWN and self._case_start_error:
            return self._case_start_error
        return None

    def _use_device(self, identifier: Optional[str]) -> None:
        """Point the keywords, the values and the screen captures at a step's device; a step with no device changes nothing."""
        if identifier is not None:
            self.screen, self.keyword_map = self._devices[identifier]
            self.elements = self.screen.elements
            self.session.idle.use(identifier)
            self._device = identifier

    def _step_extra(self, session_id: str) -> dict[str, str]:
        """What every event of a module or a keyword carries: its session, and its device when the step names one."""
        return {"session_id": session_id, **({"device": self._device} if self._device else {})}

    def _clear_failure(self) -> None:
        self._last_failure_reason: Optional[str] = None
        self._last_failure_code: Optional[str] = None
        self._last_failure_status = EventStatus.FAIL
        self._last_failure_hint: Optional[str] = None
        self._last_failure_device: Optional[str] = None

    def _note_failure(self, reason: str, code: str, status: EventStatus = EventStatus.FAIL, hint: Optional[str] = None) -> None:
        """Record the latest failure reason, and log it where logs are kept."""
        self._last_failure_reason = reason
        self._last_failure_code = code
        self._last_failure_status = status
        spec = ERROR_REGISTRY.get(code)
        self._last_failure_hint = hint or (spec.hint if spec else None)
        self._last_failure_device = self._device
        # With no handler, Python writes the bare reason to stderr, a second copy of what the output shows.
        if execution_logger.hasHandlers():
            execution_logger.error(reason)

    def _unknown_step_reason(self, name: str) -> str:
        """Reason for a step that resolves to neither a module nor a keyword."""
        return f"'{name}' is not a keyword or a module.{suggest_keyword(name, self.keyword_map)}"

    def _failure_extra(self, status: EventStatus, reason: Optional[str]) -> dict[str, str]:
        """What the runner knows of the failure this event reports: the next step, and the device of the step that failed."""
        failed = status in (EventStatus.FAIL, EventStatus.ERROR)
        if not (failed and reason and reason == self._last_failure_reason):
            return {}
        known = {"hint": self._last_failure_hint, "device": self._last_failure_device}
        return {name: value for name, value in known.items() if value}

    def _screens(self) -> list[tuple[Optional[str], Session]]:
        """Screens for the current case when isolated, or for every device in a shared run."""
        if self._case_start_error is not None:
            return []
        if not self._devices:
            return [(None, self.screen)]
        return [
            (identifier, session) for identifier, (session, _) in self._devices.items()
            if self._case_scope_devices is None or identifier in self._case_scope_devices
        ]

    def _capture_dir(self, screen: Session) -> Optional[str]:
        """Where a failure's captures go, or None when captures are off or the driver is closed."""
        output_dir = self.config.capture_dir
        if not output_dir or not self._screen_readable(screen):
            return None
        return output_dir

    def _screen_readable(self, screen: Session) -> bool:
        return self._driver_open(screen) and bool(screen.optics.get_element_source().instances)

    @staticmethod
    def _driver_open(screen: Session) -> bool:
        """Best-effort check that the driver session is still alive.

        Drivers expose their live handle as ``page`` (Playwright) or ``driver``
        (Appium/Selenium); a present-but-None handle means the run's own teardown
        already terminated it, so capture attempts would only raise. Handles must
        be read off the wrapper's ``active_instance`` -- ``InstanceFallback``
        routes attribute access through ``__getattr__``, which hides the real
        value behind a generated callable.
        """
        driver_fallback = getattr(screen, "driver", None)
        if driver_fallback is None:
            return False
        active_driver = getattr(driver_fallback, "active_instance", None)
        driver = active_driver if active_driver is not None else driver_fallback
        return all(
            getattr(driver, attr) is not None
            for attr in ("page", "driver")
            if hasattr(driver, attr)
        )

    @staticmethod
    def _strategy_manager(screen: Session) -> StrategyManager:
        return StrategyManager(
            screen.optics.get_element_source(),
            screen.optics.get_text_detection(),
            screen.optics.get_image_detection(),
        )

    @staticmethod
    def _save_screenshot(strategy_manager: StrategyManager, name: str, output_dir: str, time_stamp: str) -> None:
        """Save what a device shows; a device that gives no screenshot still gives its page source."""
        try:
            utils.save_screenshot(strategy_manager.capture_screenshot(), name, output_dir, time_stamp)
        except Exception as e:
            internal_logger.warning("Screenshot '%s' skipped: %s", name, e)

    def _capture_failure_artifacts(self, test_case: str) -> None:
        """Save the screenshot and page source that each device shows when a test case fails, named after the test case and the device."""
        time_stamp = utils.capture_time_stamp()
        for identifier, screen in self._screens():
            output_dir = self._capture_dir(screen)
            if output_dir is None:
                continue
            label = "_".join(filter(None, (f"failure_{test_case}", identifier)))
            try:
                with self.session.idle.busy(identifier):
                    strategy_manager = self._strategy_manager(screen)
                    self._save_screenshot(strategy_manager, label, output_dir, time_stamp)
                    if not strategy_manager.pagesource_strategies:
                        continue
                    page_source, _ = strategy_manager.capture_pagesource()
                utils.save_page_source_file(mask_secrets(page_source), label, output_dir, time_stamp)
            except Exception as e:
                internal_logger.warning("Failure capture '%s' skipped: %s", label, e)

    def _run_step(
        self, name: str, method: Callable, candidates: list[list[Any]], store_as: str | None,
    ) -> tuple[dict[str, str], dict[str, str]]:
        """Run a batch keyword and collect its stored values and recovery steps for the report."""
        names = test_context.element_names.get({})
        self.heals.pop()
        try:
            stored = run_step(name, method, candidates, self.elements, store_as)
        finally:
            heal = self.heals.pop()
        return stored, heal_extra(heal, self._steps_with_refs(heal, names)) if heal else {}

    def _steps_with_refs(self, heal: dict[str, Any], names: dict[str, str]) -> list[dict[str, Any]]:
        """Restore suite element references in positional and named arguments of the suggested steps."""
        refs = {}
        for value, name in names.items():
            refs.setdefault(utils.without_prefix(value, SENSITIVE_PREFIX), f"${{{name}}}")
        steps = []
        for step in heal.get("suggested_steps", []):
            params = step.get("params", [])
            _, named = split_params_by_signature(self.keyword_map.get(step["keyword"]), params)
            named_refs = {f"{key}={value}": f"{key}={refs[value]}" for key, value in named.items() if value in refs}
            steps.append({**step, "params": [refs.get(p, named_refs.get(p, p)) for p in params]})
        return steps


async def queue_event(event: Event, event_manager) -> None:
    """Queue an event for async processing."""
    recorder = test_context.repeat_recorder.get()
    if recorder is not None:
        recorder.event(event)
    if internal_logger.isEnabledFor(logging.DEBUG):
        internal_logger.debug(f"Queueing event: {event.model_dump()}")
    await event_manager.publish_event(event)


# A stopped run leaves its test case open, so the report marks it E0706.
_STOPS = (KeyboardInterrupt, SystemExit)
_STOPPED = "The run was stopped."
_PYTEST_FAILED = "Pytest execution failed"


def _plan_report(session_id: str, test_cases: Optional[TestCaseNode]) -> None:
    handler = get_junit_handler_registry().get_handler(session_id)
    if handler is not None:
        handler.plan_run(session_id, run_plan(test_cases))


class SetupGuard:
    """After a failed suite setup nothing but the suite teardown runs; after a failed test setup, not its test.

    A run a popup stopped is the same: only the suite teardown, which may close the app, still runs."""

    def __init__(self) -> None:
        self._blocked: Dict[CaseKind, str] = {}

    def reason(self, kind: CaseKind) -> Optional[str]:
        return self._blocked.get(kind)

    def stop(self, reason: str) -> None:
        self._blocked.update(dict.fromkeys((CaseKind.SUITE_SETUP, CaseKind.SETUP, CaseKind.TEST, CaseKind.TEARDOWN), reason))

    def record(self, kind: CaseKind, passed: bool, failure: Optional[str]) -> None:
        if kind is CaseKind.SETUP:
            self._blocked.pop(CaseKind.TEST, None)
        if passed:
            return
        if kind is CaseKind.SUITE_SETUP:
            reason = f"Suite setup failed: {failure}"
            self._blocked.update(dict.fromkeys((CaseKind.SETUP, CaseKind.TEST, CaseKind.TEARDOWN), reason))
        elif kind is CaseKind.SETUP:
            self._blocked[CaseKind.TEST] = f"Setup failed: {failure}"


def run_step(name: str, method: Callable, candidates: list[list[Any]], elements: ElementData, store_as: str | None) -> dict[str, str]:
    def attempt(combo: fallback.Combo) -> dict[str, str]:
        positional, keywords = step_arguments(method, combo, elements)
        bind_params(name, method, positional, keywords)
        keyword_outcome.called(method, positional, keywords)
        return utils.call_and_store(elements, method, positional, keywords, store_as)[1]

    return fallback.run(candidates, attempt, f"keyword '{name}'")


def heal_extra(heal: dict[str, Any], steps: list[dict[str, Any]]) -> dict[str, str]:
    # Masked before json.dumps, whose escapes would hide a secret from the masking at publish.
    return {
        "healed": "true",
        "heal_summary": heal["summary"],
        "heal_steps": json.dumps(mask_secret_values(steps)),
    }


def popup_event(popup: dict, extra: dict[str, str], keyword: str, keyword_id: str, module_id: str, **context: Any) -> Event:
    """The ``popup`` event for one inspection the guard recorded; its fields travel in ``args``, since ``extra`` holds strings only."""
    verdict = popup["verdict"]
    return Event(
        entity_type=EntityType.POPUP,
        entity_id=keyword_id,
        name=keyword,
        status=EventStatus.PASS if verdict in (Verdict.HANDLED, Verdict.NONE) else EventStatus.FAIL,
        message=popup.get("popup_text") or "",
        code=popup.get("code"),
        parent_id=module_id,
        extra=extra,
        args={**popup, "session_id": extra["session_id"], "test_case": test_context.current_test_case.get(), **context},
    )


class TestRunner(Runner):
    def __init__(
        self,
        session: Session,
        keyword_map: Dict[str, Callable[..., Any]],
        result_printer: IResultPrinter,
        event_manager,
        devices: dict[str, tuple[Session, dict[str, Callable[..., Any]]]] | None = None,
        *,
        popup_run: PopupRun,
        heals: HealRecord,
        trace: RunTrajectory | None = None,
    ) -> None:
        self.session = session
        self.screen = session
        self._devices = devices or {}
        self.session_id = session.session_id
        self.test_cases = self.session.test_cases
        self.modules = self.session.modules
        self.elements = self.session.elements if self.session.elements is not None else ElementData()
        self.apis = self.session.apis if self.session.apis is not None else ApiData()
        self.keyword_map = keyword_map
        self._failed_steps_elements: List[str] = []
        self.result_printer = result_printer
        self.config = session.config
        self.event_manager = event_manager
        self._clear_failure()
        self._setup_entered: float | None = None
        self.popup_run = popup_run
        self.heals = heals
        self.locator_health = locator_health.LocatorHealth()
        self._trace = trace
        self._outcome: keyword_outcome.Outcome | None = None
        self._project_names: Counter[str] | None = None
        if hasattr(self.modules, "modules"):
            execution_logger.debug(
                "Initialized test_state: %s with %d modules",
                self.modules.modules.keys(),
                len(self.modules.modules)
            )
        self._initialize_test_state()

    def _safe_resolve_param(self, param: str) -> str:
        try:
            return self.resolve_param(param)
        except (ValueError, OpticsError):
            return param

    def _step_label(self, keyword: KeywordNode) -> str:
        return mask_secrets(self._unmasked_label(keyword))

    def _unmasked_label(self, keyword: KeywordNode) -> str:
        params = [str(self._safe_resolve_param(param)) for param in keyword.params]
        return f"{keyword.name} ({', '.join(params)})" if params else keyword.name

    def _initialize_test_state(self) -> None:
        def _init_keywords(module_node):
            keywords = []
            current_keyword = module_node.keywords_head
            while current_keyword:
                keyword_result = KeywordResult(
                    id=current_keyword.id,
                    name=current_keyword.name,
                    resolved_name=self._step_label(current_keyword),
                    elapsed="0.00s",
                    status="NOT_RUN",
                    reason="",
                )
                keywords.append(keyword_result)
                current_keyword = current_keyword.next
            return keywords

        def _init_modules(test_case_node):
            modules = []
            current_module = test_case_node.modules_head
            while current_module:
                module_result = ModuleResult(
                    id=current_module.id,
                    name=current_module.name,
                    device=current_module.device or "",
                    elapsed="0.00s",
                    status="NOT_RUN",
                    keywords=_init_keywords(current_module),
                )
                if not isinstance(module_result.keywords, list):
                    module_result.keywords = []
                modules.append(module_result)
                current_module = current_module.next
            return modules

        test_state = {}
        current_test = self.test_cases
        while current_test:
            test_result = TestCaseResult(
                id=str(uuid.uuid4()),
                name=current_test.name,
                elapsed="0.00s",
                status="NOT_RUN",
                modules=_init_modules(current_test),
            )
            if not isinstance(test_result.modules, list):
                test_result.modules = []
            test_state[current_test.name] = test_result
            current_test = current_test.next
        self.result_printer.test_state = test_state
        internal_logger.debug(
            "Initialized test_state: %s with %d modules",
            test_state.keys(),
            sum(len(m.modules) for m in test_state.values())
        )

    def resolve_param(self, param: str) -> str:
        var_name = utils.whole_var_name(param)
        if var_name is None:
            return param
        resolved_value = self.elements.get_first(var_name)
        if resolved_value is None:
            raise undefined_element(var_name)
        internal_logger.debug(f"Resolved '{param}' to '{resolved_value}'")
        return resolved_value

    def _init_test_case(self, test_case: str) -> TestCaseResult:
        test_context.current_test_case.set(test_case)
        return self.result_printer.test_state.get(
            test_case,
            TestCaseResult(
                id=str(uuid.uuid4()), name=test_case, elapsed="0.00s", status="NOT_RUN"
            ),
        )

    def _find_result(
        self,
        test_case_name: str,
        module: Optional[ModuleNode] = None,
        keyword_id: Optional[str] = None,
    ) -> TestCaseResult | ModuleResult | KeywordResult:
        test_result = self.result_printer.test_state.get(test_case_name)
        if not test_result:
            raise ValueError(f"Test case {test_case_name} not found in test_state")
        if module is None:
            return test_result
        for module_result in test_result.modules:
            if module_result.id == module.id:
                if keyword_id is None:
                    return module_result
                for keyword_result in module_result.keywords:
                    if keyword_result.id == keyword_id:
                        internal_logger.debug(
                            f"Found keyword: {keyword_result.name} (id: {keyword_id})"
                        )
                        return keyword_result
                raise ValueError(
                    f"Keyword id {keyword_id} not found in module {module.name}"
                )
        raise ValueError(f"Module {module.name} not found in test_state")

    def _step_resolves(self, module_name: str) -> bool:
        definition = (
            self.modules.get_module_definition(module_name)
            if self.modules is not None
            else None
        )
        if definition:
            return True
        func_name = "_".join(module_name.split()).lower()
        return func_name in self.keyword_map

    def _update_status(
        self,
        result: TestCaseResult | ModuleResult | KeywordResult,
        status: str,
        elapsed: Optional[float] = None,
        test_case_name: str = "",
    ) -> None:
        result.status = status
        if elapsed is not None:
            result.elapsed = f"{elapsed:.2f}s"
        if test_case_name:
            internal_logger.debug(
                f"Updating status for {result.__class__.__name__}: {result.name} -> {status}"
            )
            test_case_result = self.result_printer.test_state.get(test_case_name)
            if test_case_result:
                self.result_printer.print_tree_log(test_case_result, result)

    async def _send_event(
        self,
        entity_type: EntityType,
        node: Node,
        status: EventStatus,
        reason: Optional[str] = None,
        parent_id: Optional[str] = None,
        args: Optional[List[Any]] = None,
        start_time: Optional[float] = None,
        end_time: Optional[float] = None,
        elapsed: Optional[float] = None,
        logs: Optional[List[logging.LogRecord]] = None,
        stored: dict[str, str] | None = None,
        code: Optional[str] = None,
        healed: dict[str, str] | None = None,
        lookups: dict[str, float] | None = None,
        warning: Optional[str] = None,
        rescued: dict[str, str] | None = None,
    ) -> None:
        log_messages = None
        if logs is not None:
            log_messages = [
                record.getMessage()
                if isinstance(record, logging.LogRecord)
                else str(record)
                for record in logs
            ]
        event = Event(
            entity_type=entity_type,
            entity_id=node.id,
            name=node.name,
            status=status,
            message=reason or "",
            code=code,
            parent_id=parent_id,
            extra={
                **({"session_id": self.session_id, "kind": node.kind.value, **node.repeat_attributes()} if isinstance(node, TestCaseNode)
                   else self._step_extra(self.session_id)),
                **({"stored": json.dumps(stored)} if stored else {}),
                **(healed or {}),
                **(rescued or {}),
                **({"lookup_times": json.dumps(lookups)} if lookups else {}),
                **({"warning": warning} if warning else {}),
                **self._failure_extra(status, reason),
            },
            args=args,
            start_time=start_time,
            end_time=end_time,
            elapsed=elapsed,
            logs=log_messages,
        )
        await queue_event(event, self.event_manager)

    async def _execute_keyword(
        self,
        keyword_node: KeywordNode,
        module_node: ModuleNode,
        test_case_result: TestCaseResult,
    ) -> bool:
        capture_handler = LogCaptureBuffer()
        execution_logger.addHandler(capture_handler)
        try:
            keyword_result = self._find_result(
                test_case_result.name, module_node, keyword_node.id
            )
            internal_logger.debug(
                "Executing keyword: %s (id: %s)", keyword_node.name, keyword_node.id
            )
            start_time = time.time()

            keyword_node.state = State.RUNNING
            await self._send_event(
                EntityType.KEYWORD,
                keyword_node,
                EventStatus.RUNNING,
                parent_id=module_node.id,
                start_time=start_time,
            )
            self._update_status(
                keyword_result, "RUNNING", time.time() - start_time, test_case_result.name
            )

            func_name = "_".join(keyword_node.name.split()).lower()
            method = self.keyword_map.get(func_name)
            if not method:
                await self._handle_keyword_not_found(keyword_node, module_node, keyword_result, start_time, test_case_result)
                return False

            params, store_as = utils.split_store_as(keyword_node.params)
            param_candidates = await self._build_param_candidates(keyword_node, method, params, module_node, keyword_result, start_time, test_case_result, capture_handler)
            if param_candidates is None:
                return False

            result = await self._try_execute_with_fallback(
                method, param_candidates, keyword_node, module_node, keyword_result, start_time, test_case_result, capture_handler,
                store_as=store_as,
            )
            return bool(result)
        finally:
            execution_logger.removeHandler(capture_handler)
            await self._publish_popup_events(keyword_node, module_node)

    async def _publish_popup_events(self, keyword_node: KeywordNode, module_node: ModuleNode) -> None:
        popups = self.popup_run.drain()
        if not popups:
            return
        step, keyword = 1, module_node.keywords_head
        while keyword and keyword.id != keyword_node.id:
            step, keyword = step + 1, keyword.next
        for popup in popups:
            await queue_event(
                popup_event(popup, self._step_extra(self.session_id), keyword_node.name, keyword_node.id, module_node.id,
                            module=module_node.name, step_index=step),
                self.event_manager,
            )

    async def _handle_keyword_not_found(self, keyword_node, module_node, keyword_result, start_time, test_case_result):
        keyword_node.state = State.COMPLETED_FAILED
        reason = keyword_not_found(keyword_node.name, self.keyword_map).summary
        self._note_failure(reason, Code.E0402)
        keyword_result.reason = reason
        keyword_result.hint = self._last_failure_hint or ""
        await self._send_event(
            EntityType.KEYWORD,
            keyword_node,
            EventStatus.FAIL,
            reason=reason,
            code=Code.E0402,
            parent_id=module_node.id,
            start_time=start_time,
            end_time=time.time(),
            elapsed=time.time() - start_time,
        )
        self._update_status(keyword_result, "FAIL", time.time() - start_time, test_case_result.name)

    async def _build_param_candidates(self, keyword_node, method, params, module_node, keyword_result, start_time, test_case_result, capture_handler):
        try:
            return step_candidates(method, params, self.elements)
        except OpticsError as error:
            await self._handle_element_not_found(keyword_node, module_node, keyword_result, start_time, test_case_result, error, capture_handler)
            return None

    async def _handle_element_not_found(self, keyword_node, module_node, keyword_result, start_time, test_case_result, error, capture_handler):
        keyword_node.state = State.COMPLETED_FAILED
        reason = error.summary
        self._note_failure(reason, Code.E0201, hint=error.own_hint)
        keyword_result.reason = reason
        keyword_result.hint = self._last_failure_hint or ""
        await self._send_event(
            EntityType.KEYWORD,
            keyword_node,
            EventStatus.FAIL,
            reason,
            code=Code.E0201,
            parent_id=module_node.id,
            start_time=start_time,
            end_time=time.time(),
            elapsed=time.time() - start_time,
            logs=capture_handler.records,
        )
        self._update_status(keyword_result, "FAIL", time.time() - start_time, test_case_result.name)

    async def _try_execute_with_fallback(
        self, method, param_candidates, keyword_node, module_node, keyword_result, start_time, test_case_result, capture_handler,
        store_as=None,
    ):
        try:
            with keyword_outcome.capture() as outcome:
                self._outcome = outcome
                stored, healed = self._run_step(keyword_node.name, method, param_candidates, store_as)
        except Exception as exc:
            await self._handle_keyword_failure(
                keyword_node, module_node, keyword_result, start_time, test_case_result, exc, capture_handler, outcome.lookup_s,
            )
            return None if isinstance(exc, fallback.FallbackExhausted) else False
        keyword_result.stored = stored
        keyword_node.state = State.COMPLETED_PASSED
        self.locator_health.add(outcome.locators, self._device)
        await self._send_event(
            EntityType.KEYWORD,
            keyword_node,
            EventStatus.PASS,
            parent_id=module_node.id,
            start_time=start_time,
            end_time=time.time(),
            elapsed=time.time() - start_time,
            logs=capture_handler.records,
            stored=stored,
            healed=healed,
            lookups=outcome.lookup_s,
            rescued=locator_health.step_extra(outcome.locators),
        )
        self._update_status(keyword_result, "PASS", time.time() - start_time, test_case_result.name)
        return True

    async def _handle_keyword_failure(
        self, keyword_node, module_node, keyword_result, start_time, test_case_result, exc, capture_handler, lookups=None,
    ):
        keyword_node.state = State.COMPLETED_FAILED
        explanation = explain(exc)
        reason = explanation.summary
        status = EventStatus.ERROR if is_dead_session_error(exc) else EventStatus.FAIL
        code = exc.code if isinstance(exc, OpticsError) else Code.X0401
        self._note_failure(reason, code, status, explanation.hint)
        execution_logger.debug("Failure detail for %s: %s", keyword_node.name, " <- ".join(explanation.detail))
        keyword_result.reason = reason
        keyword_result.hint = self._last_failure_hint or ""
        await self._send_event(
            EntityType.KEYWORD,
            keyword_node,
            status,
            reason,
            code=code,
            parent_id=module_node.id,
            start_time=start_time,
            end_time=time.time(),
            elapsed=time.time() - start_time,
            logs=capture_handler.records,
            lookups=lookups,
        )
        self._update_status(keyword_result, "FAIL", time.time() - start_time, test_case_result.name)
        self._save_failure_elements(test_case_result.name, keyword_result.resolved_name)

    def _save_failure_elements(self, test_case: str, step: str) -> None:
        """Keep the screen's compact element list for failed_steps_elements.json, to fix a failed step's locators."""
        get_elements = self.keyword_map.get("get_interactive_elements")
        if get_elements is None or self._capture_dir(self.screen) is None:
            return
        try:
            device = {"device": self._device} if self._device else {}
            record = {"test_case": test_case, **device, "step": step, "elements": get_elements(compact=True)}
            self._failed_steps_elements.append(json.dumps(mask_secret_values(record), indent=2, ensure_ascii=False))
        except Exception as e:
            internal_logger.warning("Element list for the failed step skipped: %s", e)

    def _write_failed_steps_elements(self) -> None:
        """Write the run's failed-step element lists once, as one JSON array."""
        output_dir = self.config.capture_dir
        if not self._failed_steps_elements or output_dir is None:
            return
        try:
            with open(os.path.join(output_dir, "failed_steps_elements.json"), "w", encoding="utf-8") as f:
                f.write("[\n" + ",\n".join(self._failed_steps_elements) + "\n]\n")
        except OSError as e:
            internal_logger.warning("failed_steps_elements.json not written: %s", e)

    async def _capture_end_of_run_artifacts(self) -> None:
        """Save what each device shows at the end of the run, and report the on-screen errors of all of them once."""
        error_defs = getattr(self.session, "error_definitions", None)
        rules = error_defs.get_all() if error_defs else {}
        detected: list[dict] = []
        stamp = None
        for identifier, screen in self._screens():
            if not self._screen_readable(screen):
                internal_logger.debug("End-of-run artifact capture skipped: driver session unavailable.")
                continue
            try:
                with self.session.idle.busy(identifier):
                    searchable, timestamp = self._read_final_screen(identifier, self._strategy_manager(screen), bool(rules))
            except Exception as e:
                internal_logger.warning("End-of-run artifact capture failed: %s", e)
                if rules:
                    await self._report_screen_check_error(identifier, e)
                continue
            stamp = stamp or timestamp
            if searchable:
                device = {"device": identifier} if identifier else {}
                matched = detect_errors_in_text(searchable, rules, context_label="end_of_run")
                detected.extend({**error, **device} for error in matched)
        await self._report_detected_errors(detected, stamp, self.session.config.execution_output_path)

    def _read_final_screen(self, identifier: str | None, strategy: StrategyManager, check: bool) -> tuple[str, str | None]:
        """Read one device's final screen for the configured checks and optional captures."""
        output_dir = self.session.config.capture_dir
        name = "_".join(filter(None, ("end_of_run", identifier)))
        time_stamp = utils.capture_time_stamp()
        if not check:
            if output_dir is not None:
                self._save_end_of_run_captures(identifier, strategy, name, output_dir, time_stamp)
            return "", None
        saved_frame = False

        def save_frame(frame: Any) -> None:
            nonlocal saved_frame
            saved_frame = True
            self._save_frame(frame, name, output_dir, time_stamp)

        screen = strategy.read_screen_text(on_frame=save_frame if output_dir is not None else None)
        if output_dir is not None:
            self._save_read_artifacts(identifier, strategy, screen, saved_frame, name, output_dir, time_stamp)
        return screen.text, screen.timestamp or time_stamp

    def _save_read_artifacts(
        self, identifier: str | None, strategy: StrategyManager, screen: Any,
        saved_frame: bool, name: str, output_dir: str, time_stamp: str,
    ) -> None:
        if screen.page_source:
            self._write_page_source(identifier, screen.page_source, screen.timestamp or time_stamp, name, output_dir, time_stamp)
        if not saved_frame and strategy.screenshot_strategies:
            self._save_screenshot(strategy, name, output_dir, time_stamp)

    @staticmethod
    def _save_frame(frame: Any, name: str, output_dir: str | None, time_stamp: str) -> None:
        if output_dir is None:
            return
        try:
            utils.save_screenshot(frame, name, output_dir, time_stamp)
        except OSError as e:
            internal_logger.warning("Screenshot '%s' not saved: %s", name, e)

    def _save_end_of_run_captures(
        self, identifier: str | None, strategy: StrategyManager, name: str, output_dir: str, time_stamp: str,
    ) -> None:
        if strategy.screenshot_strategies:
            self._save_screenshot(strategy, name, output_dir, time_stamp)
        if not strategy.pagesource_strategies:
            return
        try:
            page_source, timestamp = strategy.capture_pagesource()
        except Exception as e:
            internal_logger.warning("End-of-run page source skipped: %s", e)
            return
        if page_source:
            self._write_page_source(identifier, page_source, timestamp, name, output_dir, time_stamp)

    @staticmethod
    def _write_page_source(
        identifier: str | None, page_source: str, timestamp: str, name: str, output_dir: str, time_stamp: str,
    ) -> None:
        try:
            if identifier is not None:
                # One log of unnamed entries cannot say which device showed a page.
                utils.save_page_source_file(mask_secrets(page_source), name, output_dir, time_stamp)
            else:
                save = utils.save_page_source_html if utils.is_html_source(page_source) else utils.save_page_source
                save(mask_secrets(page_source), timestamp, output_dir)
                internal_logger.debug("End-of-run page source saved.")
        except OSError as e:
            internal_logger.warning("End-of-run page source not saved: %s", e)

    async def _report_screen_check_error(self, identifier: str | None, error: Exception) -> None:
        name = (
            f"{ON_SCREEN_ERROR_CHECK_INCOMPLETE_CASE} on {identifier}"
            if identifier and len(self._devices) > 1
            else ON_SCREEN_ERROR_CHECK_INCOMPLETE_CASE
        )
        result = TestCaseResult(id=str(uuid.uuid4()), name=name, elapsed="0.00s", status="FAIL")
        self.result_printer.test_state[name] = result
        self.result_printer.print_tree_log(result)
        extra = {"session_id": self.session_id, "kind": CaseKind.TEST.value}
        if identifier:
            extra["device"] = identifier
        event = Event(entity_type=EntityType.TEST_CASE, entity_id=result.id, name=name, status=EventStatus.RUNNING, extra=extra)
        await queue_event(event, self.event_manager)
        explanation = explain(error)
        await queue_event(event.model_copy(update={
            "status": EventStatus.ERROR,
            "message": f"Final screen check could not complete. {explanation.summary}",
            "code": explanation.code or Code.X0401,
            "extra": {**extra, **({"hint": explanation.hint} if explanation.hint else {})},
        }), self.event_manager)

    async def _report_detected_errors(self, matched: list[dict], timestamp: Optional[str], output_dir: str) -> None:
        try:
            if not matched:
                return
            for m in matched:
                execution_logger.warning(
                    "ON-SCREEN ERROR DETECTED%s — code: %s | matched_on: %s | match_string: '%s' | severity: %s | %s",
                    f" on {m['device']}" if m.get("device") else "",
                    m["error_code"], m["matched_on"], m.get("match_string", ""),
                    m.get("severity", ""), m.get("description", ""),
                )
            out_path = os.path.join(output_dir, f"detected_errors_{self.session_id}.json")
            try:
                with open(out_path, "w", encoding="utf-8") as f:
                    json.dump({"timestamp": timestamp, "detected": matched}, f, indent=2)
                internal_logger.debug("Detected errors written to %s", out_path)
            except OSError as e:
                internal_logger.warning("Detected errors JSON not saved: %s", e)
            detection = TestCaseResult(id=str(uuid.uuid4()), name=ON_SCREEN_ERROR_CASE, elapsed="0.00s", status="FAIL")
            self.result_printer.test_state[ON_SCREEN_ERROR_CASE] = detection
            self.result_printer.print_tree_log(detection)
            handler = get_junit_handler_registry().get_handler(self.session_id)
            if handler:
                handler.add_detected_errors(self.session_id, matched)
            await self._send_event(
                EntityType.TEST_CASE, TestCaseNode(name=ON_SCREEN_ERROR_CASE, id=detection.id), EventStatus.FAIL,
                reason="; ".join(describe_detected_error(m) for m in matched),
            )
        except Exception as e:
            internal_logger.warning("Error detection scan failed: %s", e)

    async def _process_module(
        self,
        module_node: ModuleNode,
        test_case_result: TestCaseResult,
        dry_run: bool,
    ) -> bool:
        self._use_device(module_node.device)
        module_result = self._find_result(test_case_result.name, module_node)
        if module_node.device is not None:
            # The labels were made before the step had its device, from the values that all devices share.
            keyword = module_node.keywords_head
            for keyword_result in module_result.keywords:
                keyword_result.resolved_name = self._step_label(keyword)
                keyword = keyword.next
        start_time = time.time()
        module_node.state = State.RUNNING
        await self._send_event(
            EntityType.MODULE,
            module_node,
            EventStatus.RUNNING,
            parent_id=test_case_result.id,
            start_time=start_time,
        )
        self._update_status(
            module_result, "RUNNING", time.time() - start_time, test_case_result.name
        )

        passed = await self._run_module_steps(module_node, module_result, test_case_result, dry_run)
        module_node.state = State.COMPLETED_PASSED if passed else State.COMPLETED_FAILED
        await self._send_event(
            EntityType.MODULE,
            module_node,
            EventStatus.PASS if passed else self._last_failure_status,
            reason=None if passed else self._last_failure_reason,
            code=None if passed else self._last_failure_code,
            parent_id=test_case_result.id,
            start_time=start_time,
            end_time=time.time(),
            elapsed=time.time() - start_time,
        )
        self._update_status(
            module_result, "PASS" if passed else "FAIL", time.time() - start_time, test_case_result.name
        )
        return passed

    async def _run_module_steps(
        self,
        module_node: ModuleNode,
        module_result: ModuleResult,
        test_case_result: TestCaseResult,
        dry_run: bool,
    ) -> bool:
        if not self._step_resolves(module_node.name):
            reason = self._unknown_step_reason(module_node.name)
            self._note_failure(reason, Code.E0402)
            module_result.reason = reason
            module_result.hint = self._last_failure_hint or ""
            return False
        current = module_node.keywords_head
        while current:
            if dry_run:
                passed = await self._dry_run_step(current, module_node, test_case_result)
            else:
                self._outcome = None
                # read before the step, which can store over a value it names; the trajectory masks it whole
                label = self._unmasked_label(current) if self._trace else ""
                passed = await self._execute_keyword(current, module_node, test_case_result)
                if self._trace is not None:
                    self._trace_step(self._trace, label, current, self._find_result(test_case_result.name, module_node, current.id))
            if not passed:
                return False
            current = current.next
        return True

    def _trace_step(self, trace: RunTrajectory, label: str, keyword_node: KeywordNode, result: Any) -> None:
        """add the step to the run's trajectory; one that cannot be added is logged and never fails the run."""
        outcome = self._outcome or keyword_outcome.Outcome()
        try:
            run = StepRun(
                keyword_node, label, result.status, result.reason, self._device, outcome.calls,
                outcome.silent, result.stored, self.heals.take_trajectories(), outcome.refused,
            )
            trace.step(run, self._read_rows() if outcome.calls else None)
        except Exception as e:
            internal_logger.warning("Step '%s' left out of the trajectory: %s", keyword_node.name, e)

    def _read_rows(self) -> list[dict] | None:
        """the rows of the current device's screen, or None when it cannot be read, as after a step closed the app."""
        try:
            if not self._screen_readable(self.screen):
                return None
            return read_screen(SimpleNamespace(
                strategy_manager=self._strategy_manager(self.screen), element_source=self.screen.optics.get_element_source(),
            ))
        except Exception as e:
            internal_logger.debug("Screen for the trajectory unreadable: %s", e)
            return None

    def _write_trajectory(self) -> None:
        if self._trace is not None:
            stores = [self.elements, *(screen.elements for screen, _ in self._devices.values())]
            secrets = set().union(*(store.secrets for store in stores if store is not None))
            self._trace.write(self.config.execution_output_path, self.session_id, secrets)

    def _case_entered(self, kind: CaseKind) -> float:
        """The start of what this case can hear: a setup or a test hears what the setups directly before it made the device say."""
        carried, self._setup_entered = self._setup_entered, None
        entered = time.monotonic()
        if carried is not None and kind in (CaseKind.SETUP, CaseKind.TEST):
            entered = carried
        if kind in (CaseKind.SUITE_SETUP, CaseKind.SETUP):
            self._setup_entered = entered
        return entered

    async def _process_test_case(
        self, test_case: str, dry_run: bool = False
    ) -> TestCaseResult:
        start_time = time.time()
        self._clear_failure()
        use_secrets(self.elements.secrets)
        testcase_id = str(uuid.uuid4())
        test_case_result = self._init_test_case(test_case)
        current = self.test_cases
        while current and current.name != test_case:
            current = current.next
        if not current:
            self._update_status(
                test_case_result,
                "FAIL",
                time.time() - start_time,
                test_case_result.name,
            )
            await self._send_event(
                EntityType.TEST_CASE,
                TestCaseNode(name=test_case, id=testcase_id),
                EventStatus.FAIL,
                reason=f"Test case not found: {test_case}",
                code=Code.E0702,
                start_time=start_time,
                end_time=time.time(),
                elapsed=time.time() - start_time,
            )
            return test_case_result

        if current.logical_case is not None and current.kind is CaseKind.TEST:
            test_context.current_test_case.set(current.logical_case)
        test_context.case_started.set(self._case_entered(current.kind))
        current.id = testcase_id
        test_case_result = TestCaseResult(
            id=testcase_id,
            name=test_case_result.name,
            elapsed=test_case_result.elapsed,
            status=test_case_result.status,
            modules=test_case_result.modules,
        )
        self.result_printer.test_state[test_case] = test_case_result
        current.state = State.RUNNING
        await self._send_event(
            EntityType.TEST_CASE, current, EventStatus.RUNNING, start_time=start_time
        )
        self._update_status(
            test_case_result, "RUNNING", time.time() - start_time, test_case_result.name
        )

        if self._trace is not None:
            self._trace.case_started(current.name)
        case_ready = self._start_case_scope(current, dry_run)
        if not (case_ready and await self._run_case_modules(current, test_case_result, dry_run)):
            current.state = State.COMPLETED_FAILED
            await self._send_event(
                EntityType.TEST_CASE,
                current,
                self._last_failure_status,
                reason=self._last_failure_reason,
                code=self._last_failure_code,
                start_time=start_time,
                end_time=time.time(),
                elapsed=time.time() - start_time,
            )
            self._update_status(test_case_result, "FAIL", time.time() - start_time, test_case_result.name)
            if self._trace is not None:
                self._trace.case_ended(current.name, "FAIL", self._last_failure_reason)
            # After the result: a waiting device that is slow to answer holds the capture, and must not hold the result.
            if case_ready and not dry_run:
                self._capture_failure_artifacts(current.name)
            return test_case_result

        current.state = State.COMPLETED_PASSED
        await self._send_event(
            EntityType.TEST_CASE,
            current,
            EventStatus.PASS,
            start_time=start_time,
            end_time=time.time(),
            elapsed=time.time() - start_time,
        )
        self._update_status(
            test_case_result, "PASS", time.time() - start_time, test_case_result.name
        )
        if self._trace is not None:
            self._trace.case_ended(current.name, "PASS", None)
        return test_case_result

    async def _run_case_modules(
        self, case: TestCaseNode, result: TestCaseResult, dry_run: bool,
    ) -> bool:
        module = case.modules_head
        while module:
            if not await self._process_module(module, result, dry_run):
                return False
            module = module.next
        return True

    def _dry_run_keyword(self, keyword_node: KeywordNode, keyword_result: Any = None, path: tuple[str, ...] = ()) -> None:
        """Resolve a keyword's params without running it; raise what a run would fail on before acting."""
        written, store_as = utils.split_store_as(keyword_node.params)
        method = self.keyword_map.get("_".join(keyword_node.name.split()).lower())
        # A step dry run skips may set these names, so they hold placeholders instead of failing as undefined.
        self._hold_placeholders(names_only_the_run_knows(method, keyword_node.params, self.elements, self._names_the_project_may_define()))
        params = utils.substitute_inline(method, written, self.elements)
        raw = utils.raw_param_indices(method)
        resolved_params = [param if i in raw else self.resolve_param(param) for i, param in enumerate(params)]
        value = dry_run_value(method, keyword_node.params, self.elements, self._names_the_project_may_define())
        module = dry_run_module(method, keyword_node.params, self.elements, self._names_the_project_may_define())
        undefined = undefined_names(method, keyword_node.params, self.elements, self._names_the_project_may_define())
        args = dry_run_args(method, keyword_node.params, self.elements, self._names_the_project_may_define())
        # Nothing runs here, so define the names a run would set.
        if store_as is not None:
            utils.require_store_name(store_as)
        self._hold_placeholders(defined_variables(method, keyword_node.params))
        if isinstance(keyword_result, KeywordResult):
            keyword_result.resolved_name = mask_secrets(
                f"{keyword_node.name} ({', '.join(resolved_params)})" if resolved_params else keyword_node.name
            )
        if method is None:
            raise keyword_not_found(keyword_node.name, self.keyword_map)
        self._check_params(
            keyword_node.name, method, dry_run_candidates(method, keyword_node.params, self.elements, self._names_the_project_may_define())
        )
        if undefined:
            raise undefined[0]
        refuse_store_as_without_value(method, store_as)
        check_dry_run_args(method, args)
        others = self._names_the_project_may_define() - Counter(names_a_step_may_define(method, keyword_node.params))
        self._hold_placeholders(dry_run_names(method, value, others))
        if module is not None:
            self._dry_run_steps(module, path)

    def _hold_placeholders(self, names: list[str]) -> None:
        for name in names:
            self.elements.store(name, dry_run_placeholder(name))

    def _dry_run_steps(self, module_name: str, path: tuple[str, ...]) -> None:
        """Check the steps of a module a step always runs, in its place, so later steps know the names they define.

        A step that fails fails with the run's ``StepFailed``: the path to it, as "Inner › Sleep: …", with its own error as the cause.
        """
        if module_name in path:
            raise OpticsError(Code.E0403, message=f"Module '{module_name}' runs itself, so a run never ends.")
        steps = self.modules.get_module_definition(module_name) if isinstance(self.modules, ModuleData) else None
        if not steps:
            raise OpticsError(Code.E0601, message=f"Module '{module_name}' not found in modules.")
        for keyword, params in steps:
            try:
                if "_".join(keyword.split()).lower() not in self.keyword_map and self.modules.get_module_definition(keyword):
                    self._dry_run_steps(keyword, (*path, module_name))
                else:
                    self._dry_run_keyword(KeywordNode(name=keyword, params=params), path=(*path, module_name))
            except OpticsError as e:
                raise StepFailed.inside(module_name, keyword, e) from e

    def _names_the_project_may_define(self) -> Counter[str]:
        """How many steps may define each name, counted once per dry run over every module.

        Every module counts: dry run walks only those a test case lists, not the ones Execute Module, Run Loop or Condition run.
        """
        if self._project_names is None:
            steps = self.modules.modules.values() if isinstance(self.modules, ModuleData) else ()
            self._project_names = Counter(
                name
                for module in steps
                for keyword, params in module
                for name in names_a_step_may_define(self.keyword_map.get("_".join(keyword.split()).lower()), params)
            )
        return self._project_names

    def _check_params(self, name: str, method: Callable, candidates: List[List[Any]]) -> None:
        """Bind every combination of values a run may try, so a step that cannot run fails in dry_run too."""
        for combo in fallback.combinations(candidates):
            bind_params(name, method, *step_arguments(method, combo, self.elements))

    async def _dry_run_step(
        self,
        keyword_node: KeywordNode,
        module_node: ModuleNode,
        test_case_result: TestCaseResult,
    ) -> bool:
        keyword_result = self._find_result(test_case_result.name, module_node, keyword_node.id)
        start_time = time.time()
        keyword_node.state = State.RUNNING
        await self._send_event(
            EntityType.KEYWORD,
            keyword_node,
            EventStatus.RUNNING,
            parent_id=module_node.id,
            start_time=start_time,
        )
        self._update_status(keyword_result, "RUNNING", 0.0, test_case_result.name)

        try:
            warning = self._dry_run_warned(keyword_node, keyword_result)
        except (ValueError, OpticsError) as e:
            explanation = explain(e)
            reason = explanation.summary
            code = e.code if isinstance(e, OpticsError) else Code.E0403
            self._note_failure(reason, code, hint=explanation.hint)
            keyword_result.reason = reason
            keyword_result.hint = self._last_failure_hint or ""
            keyword_node.state = State.COMPLETED_FAILED
            await self._send_event(
                EntityType.KEYWORD,
                keyword_node,
                EventStatus.FAIL,
                reason,
                code=code,
                parent_id=module_node.id,
                start_time=start_time,
                end_time=time.time(),
                elapsed=time.time() - start_time,
            )
            self._update_status(keyword_result, "FAIL", 0.0, test_case_result.name)
            return False

        keyword_node.state = State.COMPLETED_PASSED
        await self._send_event(
            EntityType.KEYWORD,
            keyword_node,
            EventStatus.PASS,
            parent_id=module_node.id,
            start_time=start_time,
            end_time=time.time(),
            elapsed=time.time() - start_time,
            warning=warning or None,
        )
        keyword_result.warning = warning
        self._update_status(keyword_result, "PASS", 0.0, test_case_result.name)
        return True

    def _dry_run_warned(self, keyword_node: KeywordNode, keyword_result: Any) -> str:
        """Dry-run the step, and return what its checks warn of, masked."""
        warnings: list[str] = []
        collecting = test_context.dry_run_warnings.set(warnings)
        try:
            self._dry_run_keyword(keyword_node, keyword_result)
        finally:
            test_context.dry_run_warnings.reset(collecting)
        return mask_secrets(" ".join(warnings))

    async def execute_test_case(self, test_case: str) -> TestCaseResult:
        return await self._process_test_case(test_case, dry_run=False)

    async def dry_run_test_case(self, test_case: str) -> TestCaseResult:
        return await self._process_test_case(test_case, dry_run=True)

    async def run_all(self, cases: AsyncIterable[TestCaseNode] | None = None) -> None:
        """Run the queue in order; with ``cases``, run the test cases it hands out instead, and report only those."""
        self._start_run(planned=cases is None)
        captured = False
        guard = SetupGuard()
        try:
            async for current in cases if cases is not None else self._queued():
                # The suite teardown may close the app, so the final screen is read before it.
                if current.kind is CaseKind.SUITE_TEARDOWN:
                    await self._capture_end_of_run_artifacts()
                    captured = True
                skip = guard.reason(current.kind) or self._case_start_skip(current.kind)
                if skip is not None:
                    await self._skip_test_case(current, skip)
                else:
                    result = await self.execute_test_case(current.name)
                    self._record_guard(guard, current.kind, result.status == "PASS")
            if not captured:
                await self._capture_end_of_run_artifacts()
        finally:
            self._write_failed_steps_elements()
            self._log_summaries()
            self._write_trajectory()
            if cases is not None:
                state = self.result_printer.test_state
                self.result_printer.test_state = {name: result for name, result in state.items() if result.status != "NOT_RUN"}
        self.result_printer.stop_live()

    def _record_guard(self, guard: SetupGuard, kind: CaseKind, passed: bool) -> None:
        guard.record(kind, passed, self._last_failure_reason)
        if self.popup_run.stop:
            guard.stop(f"Run stopped by a popup: {self.popup_run.stop}")

    def _log_summaries(self) -> None:
        for line in [*self.popup_run.summary_lines(), *self.locator_health.summary_lines()]:
            execution_logger.info(line)

    async def _queued(self) -> AsyncIterator[TestCaseNode]:
        current = self.test_cases
        while current:
            yield current
            current = current.next

    async def _skip_test_case(self, node: TestCaseNode, reason: str) -> None:
        # The case after this one must not hear the setup that failed.
        self._setup_entered = None
        node.state = State.SKIPPED
        await self._send_event(EntityType.TEST_CASE, node, EventStatus.NOT_RUN, reason=reason)
        result = self.result_printer.test_state.get(node.name)
        if result is not None:
            self._update_status(result, "SKIPPED", 0.0, node.name)

    def _start_run(self, planned: bool = True) -> None:
        if planned:
            _plan_report(self.session_id, self.test_cases)
        self.result_printer.start_run(len(self.result_printer.test_state))
        self.result_printer.start_live()

    async def dry_run_all(self) -> None:
        self._start_run()
        current = self.test_cases
        while current:
            await self.dry_run_test_case(current.name)
            current = current.next
        self.result_printer.stop_live()


def _fail(reason: str) -> NoReturn:
    """Fail the pytest case with the reason alone: its frames add nothing and would print their arguments unmasked."""
    pytest.fail(mask_secrets(reason), pytrace=False)


class PytestRunner(TestRunner):
    instance = None

    def __init__(
        self,
        session: Session,
        keyword_map: Dict,
        event_manager,
        devices: dict[str, tuple[Session, dict[str, Callable[..., Any]]]] | None = None,
        *,
        popup_run: PopupRun,
        heals: HealRecord,
        trace: RunTrajectory | None = None,
    ):
        super().__init__(
            session,
            keyword_map,
            NullResultPrinter(),
            event_manager,
            devices,
            popup_run=popup_run,
            heals=heals,
            trace=trace,
        )
        self._guard = SetupGuard()
        self._stop: Optional[BaseException] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._active_future: Optional[Future] = None
        self._loop_lock = threading.Lock()
        self._cases: dict[str, TestCaseNode] = {}
        current = self.test_cases
        while current:
            self._cases[current.name] = current
            current = current.next
        PytestRunner.instance = self

    def _capture_failure_artifacts(self, test_case: str) -> None:
        # A project with no devices block keeps the files that this runner gave it: none, unless each case starts its own session.
        if self._devices or self.config.case_isolation:
            super()._capture_failure_artifacts(test_case)

    def _save_failure_elements(self, test_case: str, step: str) -> None:
        pass

    async def _run_case(self, test_case: str, dry_run: bool) -> TestCaseResult:
        with test_context.case_scope(test_case):
            node = self._cases.get(test_case) or TestCaseNode(name=test_case)
            skip = self._guard.reason(node.kind) or self._case_start_skip(node.kind)
            if skip is not None:
                await self._skip_test_case(node, skip)
                pytest.skip(skip)
            try:
                result = await self._process_test_case(test_case, dry_run=dry_run)
            except _STOPS as stop:
                self._stop = stop
                pytest.exit(_STOPPED, returncode=1)
            if not dry_run:
                self._record_guard(self._guard, node.kind, result.status == "PASS")
            if self._last_failure_reason is not None:
                _fail(self._last_failure_reason)
            return result

    def execute_test_case_sync(
        self, test_case: str, dry_run: bool = False
    ) -> TestCaseResult:
        coro = self._run_case(test_case, dry_run)
        with self._loop_lock:
            future = None if self._loop is None else asyncio.run_coroutine_threadsafe(coro, self._loop)
            self._active_future = future
        if future is None:
            coro.close()
            pytest.exit(_STOPPED, returncode=1)
        try:
            return future.result()
        except CancelledError:
            pytest.exit(_STOPPED, returncode=1)
        finally:
            with self._loop_lock:
                self._active_future = None

    async def run_all(self, cases: AsyncIterable[TestCaseNode] | None = None) -> None:
        if cases is not None:
            raise OpticsError(Code.E0503, message="The pytest runner runs its own queue and takes no test cases from outside it.")
        try:
            exit_code = await self._run_pytest(list(self._cases), dry_run=False)
        finally:
            self._write_trajectory()
        reported_failure = (
            test_context.repeat_recorder.get() is not None
            and any(case.status not in ("PASS", "NOT_RUN") for case in self.result_printer.test_state.values())
        )
        failed_only = exit_code == pytest.ExitCode.TESTS_FAILED and reported_failure
        if exit_code != pytest.ExitCode.OK and not failed_only:
            raise RuntimeError(_PYTEST_FAILED)

    async def dry_run_all(self) -> None:
        if await self._run_pytest(list(self._cases), dry_run=True) != pytest.ExitCode.OK:
            raise RuntimeError(_PYTEST_FAILED)

    async def _run_pytest(self, test_cases: List[str], dry_run: bool = False) -> int:
        """Run a test suite using pytest, generating test files and handling results; returns pytest's exit code."""
        self._guard = SetupGuard()
        self._stop = None
        use_secrets(self.elements.secrets)
        _plan_report(self.session.session_id, self.test_cases)
        temp_dir = tempfile.mkdtemp()
        test_file_path = f"{temp_dir}/test_generated_{int(time.time() * 1000)}.py"
        conftest_path = f"{temp_dir}/conftest.py"
        extra = {"test_cases": ", ".join(test_cases)}

        internal_logger.debug(f"Generating test file: {test_file_path}", extra=extra)

        with open(conftest_path, "w") as f:
            f.write("""
import pytest
from optics_framework.common.runner.test_runnner import PytestRunner

@pytest.fixture
def runner():
    return PytestRunner.instance
""")

        test_code = "import pytest\n\n" + "".join(
            f"def test_{i}_{re.sub(r'\W', '_', tc)}(runner):\n"
            f"    result = runner.execute_test_case_sync({tc!r}, dry_run={dry_run})\n"
            f"    assert result.status == 'PASS', 'Test case failed with status: ' + result.status\n"
            for i, tc in enumerate(test_cases)
        )
        internal_logger.debug(f"Generated test code:\n{test_code}", extra=extra)
        with open(test_file_path, "w") as f:
            f.write(test_code)

        for module_name in list(sys.modules):  # NOSONAR the loop deletes from sys.modules
            if module_name.startswith("test_generated"):
                del sys.modules[module_name]

        junit_path = f"{self.session.config.execution_output_path}/junit_output.xml"
        loop = asyncio.get_running_loop()

        def invoke_pytest() -> int:
            # stdout carries the run's progress lines, bound before pytest starts: pytest
            # reports on stderr and captures at sys level, so neither one lands in it.
            with contextlib.redirect_stdout(sys.stderr):
                return pytest.main(
                    [
                        temp_dir,
                        f"--confcutdir={temp_dir}",
                        "-q",
                        "--capture=sys",
                        "--disable-warnings",
                        f"--junitxml={junit_path}",
                        "--no-cov",
                    ]
                )

        self._loop = loop
        try:
            with ThreadPoolExecutor(max_workers=1) as pool:
                try:
                    result = await loop.run_in_executor(pool, contextvars.copy_context().run, invoke_pytest)
                finally:
                    with self._loop_lock:
                        self._loop = None
                        if self._active_future is not None:
                            self._active_future.cancel()
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)
            self._log_summaries()
        if self._stop is not None:
            raise self._stop

        log, log_msg, status, msg = (
            (internal_logger.info, "Pytest execution completed successfully", EventStatus.PASS, "Pytest execution completed")
            if result == 0
            else (internal_logger.error, _PYTEST_FAILED, EventStatus.FAIL, _PYTEST_FAILED)
        )
        log(log_msg)
        await queue_event(
            Event(
                entity_type=EntityType.EXECUTION,
                entity_id="pytest",
                name="Pytest",
                status=status,
                message=msg,
                extra={"session_id": self.session.session_id},
            ),
            self.event_manager,
        )
        return int(result)
