from uuid import uuid4
import asyncio
import os
import json
import inspect
from abc import ABC, abstractmethod
from typing import AsyncIterable, Optional, Any, Callable
from pydantic import BaseModel, Field, ConfigDict
from optics_framework.common.session_liveness import raise_if_session_dead
from optics_framework.common.session_manager import SessionManager, Session
from optics_framework.common.runner.printers import TreeResultPrinter, TerminalWidthProvider, NullResultPrinter
from optics_framework.common.runner.event_stream import (
    EVENT_STREAM_SUBSCRIBER_ID, EventStreamPrinter, OutputMode, prints_lines, resolve_output_mode,
)
from optics_framework.common.ai_self_heal import HealRecord
from optics_framework.common.popup_guard import PopupRun
from optics_framework.common import fallback
from optics_framework.common.runner.step_params import declared_signature, new_names
from optics_framework.common.runner.test_runnner import TestRunner, PytestRunner
from optics_framework.common.logging_config import internal_logger
from optics_framework.common.models import TestCaseNode
from optics_framework.common.error import OpticsError, Code, explain
from optics_framework.common.utils import _is_list_type
from optics_framework.api.keywords import build_keywords, keyword_shapes
from optics_framework.common.events import EntityType, Event, EventManager, EventStatus, get_event_manager

NO_TEST_CASES_LOADED = "No test cases loaded"
EXECUTION_FAILED = "Execution failed"
KeywordParams = list[str | list[str]] | dict[str, str | list[str]]


class ExecutionParams(BaseModel):
    """Execution parameters with Pydantic validation."""
    model_config = ConfigDict(arbitrary_types_allowed=True)
    session_id: str = Field(default_factory=lambda: str(uuid4()))
    mode: str
    # test_cases, modules, elements, apis are now part of Session
    runner_type: str = "test_runner"
    output: OutputMode = OutputMode.AUTO
    # A batch that takes its test cases as they are handed out, as a device of a pool run does.
    cases: Optional[AsyncIterable[TestCaseNode]] = None


class Executor(ABC):
    """Abstract base class for execution strategies."""
    @abstractmethod
    async def execute(self, session: Session, runner: TestRunner) -> None:
        pass


class BatchExecutor(Executor):
    """Executes batch test cases."""

    def __init__(
        self, test_case: Optional[TestCaseNode], event_manager: EventManager, cases: Optional[AsyncIterable[TestCaseNode]] = None,
    ):
        self.test_case = test_case
        self.event_manager = event_manager
        self.cases = cases
        if not self.test_case:
            raise OpticsError(Code.E0702, message="Test case is required")

    async def execute(self, session: Session, runner: TestRunner) -> None:
        event_manager = self.event_manager
        if not session.test_cases:
            await event_manager.publish_event(Event(
                entity_type=EntityType.EXECUTION,
                entity_id=session.session_id,
                name="Execution",
                status=EventStatus.ERROR,
                message="NO_TEST_CASES_LOADED",
                extra={"session_id": session.session_id}
            ))
            raise OpticsError(Code.E0702, message="NO_TEST_CASES_LOADED")

        finish_artifacts = []
        failed = True
        try:
            await session.start_run_artifacts(finish_artifacts)
            status = EventStatus.NOT_RUN
            message = "No test case to execute"
            if self.test_case:
                await runner.run_all(self.cases)
                all_passed = all(
                    tc.status == "PASS" for tc in runner.result_printer.test_state.values())
                failed = not all_passed
                status = EventStatus.PASS if all_passed else EventStatus.FAIL
                message = "All test cases completed" if all_passed else "Some test cases failed"
            await event_manager.publish_event(Event(
                entity_type=EntityType.EXECUTION,
                entity_id=session.session_id,
                name="Execution",
                status=status,
                message=message,
                extra={"session_id": session.session_id}
            ))
            return runner.result_printer.test_state
        except Exception as e:
            await event_manager.publish_event(_execution_event(session.session_id, EventStatus.FAIL, EXECUTION_FAILED, e))
            raise
        finally:
            await session.finish_run_artifacts(finish_artifacts, failed)


class DryRunExecutor(Executor):
    """Performs dry run of test cases."""

    def __init__(self, test_case: Optional[TestCaseNode], event_manager: EventManager):
        self.test_case = test_case
        self.event_manager = event_manager
        if not self.test_case:
            raise OpticsError(Code.E0702, message="Test case is required")

    async def execute(self, session: Session, runner: TestRunner) -> None:
        status = EventStatus.FAIL
        message = "No test case to execute"
        event_manager = self.event_manager
        if not session.test_cases:
            await event_manager.publish_event(Event(
                entity_type=EntityType.EXECUTION,
                entity_id=session.session_id,
                name="Execution",
                status=EventStatus.ERROR,
                message="NO_TEST_CASES_LOADED",
                extra={"session_id": session.session_id}
            ))
            raise OpticsError(Code.E0702, message=NO_TEST_CASES_LOADED)

        if self.test_case:
            await runner.dry_run_all()
            all_passed = all(
                tc.status == "PASS" for tc in runner.result_printer.test_state.values())
            status = EventStatus.PASS if all_passed else EventStatus.FAIL
            message = "All test cases dry run completed"
        await event_manager.publish_event(Event(
            entity_type=EntityType.EXECUTION,
            entity_id=session.session_id,
            name="Execution",
            status=status,
            message=message,
            extra={"session_id": session.session_id}
        ))
        return runner.result_printer.test_state


def _deserialize_list_value(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    try:
        parsed = json.loads(value)
        return parsed if isinstance(parsed, list) else value
    except (json.JSONDecodeError, TypeError):
        return value


def _param_candidates(param: inspect.Parameter, raw: Any) -> list[Any]:
    values = fallback.normalize_values(param.name, raw)
    if not _is_list_type(param.annotation):
        return values
    return [values] if isinstance(raw, list) else [_deserialize_list_value(v) for v in values]


def _named_candidates(
    method: Callable[..., Any], sig_params: list[inspect.Parameter], params: dict[str, str | list[str]],
) -> tuple[list[list[Any]], tuple[Any, ...]]:
    named = new_names(method, params)
    candidates: list[list[Any]] = []
    element_pool: tuple[Any, ...] = ()
    for param in sig_params:
        if param.name in named:
            pool = _param_candidates(param, named[param.name])
            candidates.append(pool)
            if param.name == "element" and len(pool) > 1:
                element_pool = tuple(pool)
        elif param.default is not inspect.Parameter.empty:
            candidates.append([param.default])
        else:
            raise ValueError(f"Required parameter '{param.name}' not provided in named params")
    return candidates, element_pool


def _positional_candidates(
    method: Callable[..., Any], keyword: str, sig_params: list[inspect.Parameter], params: list[str | list[str]],
) -> tuple[list[list[Any]], tuple[Any, ...]]:
    fallback.check_arity(method, len(params), keyword)
    candidates: list[list[Any]] = []
    for i, raw in enumerate(params):
        values = fallback.normalize_values(f"param_{i}", raw)
        if i < len(sig_params) and _is_list_type(sig_params[i].annotation):
            values = [_deserialize_list_value(v) for v in values]
        candidates.append(values)
    first = candidates[0] if candidates else ()
    element_pool = tuple(first) if sig_params and sig_params[0].name == "element" and len(first) > 1 else ()
    return candidates, element_pool


def _candidates_for(
    method: Callable[..., Any], keyword: str, params: KeywordParams,
) -> tuple[list[list[Any]], tuple[Any, ...]]:
    sig = declared_signature(method) or inspect.signature(method)
    sig_params = [p for p in sig.parameters.values() if p.name != "self" and p.kind != inspect.Parameter.KEYWORD_ONLY]
    if isinstance(params, dict):
        return _named_candidates(method, sig_params, params)
    return _positional_candidates(method, keyword, sig_params, params)


async def _drain_worker(worker: asyncio.Task) -> None:
    """Wait a cancelled attempt's thread out; a further cancellation must not break out early.

    Absorbed cancellations are acknowledged with ``uncancel()``; the caller re-raises the
    original cancellation once the worker is done.
    """
    while not worker.done():
        try:
            await asyncio.wait({worker})
        except asyncio.CancelledError:  # NOSONAR S7497 - repeats absorbed here are acknowledged with uncancel(); the caller re-raises
            asyncio.current_task().uncancel()
            continue


async def run_keyword_method(
    session: Session,
    keyword: str,
    method: Callable[..., Any],
    params: KeywordParams,
    heals: HealRecord,
) -> Any:
    """Run ``method`` on ``session`` over its fallback param combinations, serialized by ``session.keyword_lock``.

    On an AI self-heal the return is ``{result, healed, heal_summary, suggested_steps}`` instead of the bare result.
    """
    candidates, element_pool = _candidates_for(method, keyword, params)

    async def attempt(combo: fallback.Combo) -> Any:
        try:
            async with session.keyword_lock:
                worker = asyncio.ensure_future(asyncio.to_thread(session.on_device, method, *combo))
                try:
                    value = await asyncio.shield(worker)
                except asyncio.CancelledError:
                    # The thread cannot be cancelled: hold the lock until it finishes, so its
                    # heal is popped from this attempt's record instead of landing in the
                    # next request's after the records are refreshed under request_lock.
                    await _drain_worker(worker)
                    raise
                finally:
                    heal_info = heals.pop()
        except Exception as e:
            if isinstance(e, OpticsError):
                raise
            raise_if_session_dead(e)
            raise OpticsError(Code.E0401, message="Keyword execution failed", cause=e) from e
        if heal_info:
            return {
                "result": value,
                "healed": True,
                "heal_summary": heal_info["summary"],
                "suggested_steps": heal_info.get("suggested_steps", []),
            }
        return value

    return await fallback.run_async(candidates, attempt, f"keyword '{keyword}'", element_pool=element_pool)


class RunnerFactory:
    """Creates runners with dependency injection."""
    @staticmethod
    def create_runner(
        session: Session,
        runner_type: str,
        use_printer: bool,
        event_manager: EventManager,
        dry_run: bool = False,
    ) -> TestRunner:
        popup_run, heals = PopupRun(), HealRecord()

        def keywords_of(part: Session) -> dict[str, Callable[..., Any]]:
            if dry_run:
                # no device opens; FlowControl needs none, and a keyword's dry-run check reads this part's project data and values
                return keyword_shapes() | build_keywords(part, device=False).keyword_map
            return build_keywords(part, part.driver is not None, popup_run, heals).keyword_map

        keyword_map = keywords_of(session)
        devices = {identifier: (device, keywords_of(device)) for identifier, device in session.devices.items()}
        if runner_type == "test_runner":
            result_printer = TreeResultPrinter.get_instance(
                TerminalWidthProvider()) if use_printer else NullResultPrinter()
            runner = TestRunner(
                session, keyword_map, result_printer, event_manager=event_manager, devices=devices, popup_run=popup_run, heals=heals,
            )
        elif runner_type == "pytest":
            runner = PytestRunner(
                session, keyword_map, event_manager=event_manager, devices=devices, popup_run=popup_run, heals=heals,
            )
        else:
            raise OpticsError(Code.E0601, message=f"Unknown runner type: {runner_type}")
        return runner


def _failure_fields(error: BaseException, session_id: str, context: str = "") -> dict[str, Any]:
    """A failure event's message, code and hint, all taken from ``error``."""
    explanation = explain(error)
    return {
        "message": f"{context}: {explanation.summary}" if context else explanation.summary,
        "code": explanation.code,
        "extra": {"session_id": session_id, **({"hint": explanation.hint} if explanation.hint else {})},
    }


def _execution_event(
    session_id: str, status: EventStatus, message: str, error: Optional[BaseException] = None
) -> Event:
    """Build a standard execution Event; with ``error``, ``message`` is the context its reason follows."""
    fields = _failure_fields(error, session_id, message) if error else {"message": message, "extra": {"session_id": session_id}}
    return Event(entity_type=EntityType.EXECUTION, entity_id=session_id, name="Execution", status=status, **fields)


class ExecutionEngine:
    """Orchestrates execution."""

    def __init__(self, session_manager: SessionManager):
        self.session_manager = session_manager
        self._event_drain_timeout_s = float(os.getenv("OPTICS_EVENT_DRAIN_TIMEOUT_S", "2.0"))

    async def _validate_execution_params(
        self,
        session: Optional[Session],
        params: ExecutionParams,
        event_manager: EventManager,
    ) -> None:
        """Validate session and test cases; publish errors and raise if invalid."""
        if not session:
            await event_manager.publish_event(Event(
                entity_type=EntityType.SESSION,
                entity_id=params.session_id,
                name="Session",
                status=EventStatus.ERROR,
                message="Session not found",
                extra={"session_id": params.session_id},
            ))
            raise OpticsError(Code.E0702, message="Session not found")
        if params.mode in ("batch", "dry_run") and not session.test_cases:
            await event_manager.publish_event(
                _execution_event(params.session_id, EventStatus.ERROR, "Test cases are required")
            )
            raise OpticsError(Code.E0702, message="Test cases are required")

    async def _create_executor(
        self,
        params: ExecutionParams,
        session: Session,
        event_manager: EventManager,
    ) -> Executor:
        """Create the mode-specific executor; publish errors and raise on failure."""
        if params.mode == "batch":
            return BatchExecutor(test_case=session.test_cases, event_manager=event_manager, cases=params.cases)
        if params.mode == "dry_run":
            return DryRunExecutor(test_case=session.test_cases, event_manager=event_manager)
        await event_manager.publish_event(
            _execution_event(params.session_id, EventStatus.ERROR, f"Unknown mode: {params.mode}")
        )
        raise OpticsError(Code.E0702, message=f"Unknown mode: {params.mode}")

    async def _run_executor(
        self,
        executor: Executor,
        session: Session,
        runner: TestRunner,
        event_manager: EventManager,
        params: ExecutionParams,
    ) -> Any:
        """Run the executor and return result; publish error and raise on failure."""
        try:
            return await executor.execute(session, runner)
        except Exception as e:
            await event_manager.publish_event(
                _execution_event(params.session_id, EventStatus.ERROR, EXECUTION_FAILED, e)
            )
            if isinstance(e, OpticsError):
                raise
            raise OpticsError(Code.E0701, message=EXECUTION_FAILED, cause=e) from e

    async def _drain_events_and_shutdown(self, event_manager: EventManager) -> None:
        """Wait for event queue to drain (with timeout), then shutdown."""
        internal_logger.debug("Event queue size before drain: %d", event_manager.event_queue.qsize())
        loop = asyncio.get_event_loop()
        deadline = loop.time() + self._event_drain_timeout_s
        while event_manager.event_queue.qsize() > 0:
            if loop.time() >= deadline:
                internal_logger.warning(
                    "Event drain timed out after %.2fs; proceeding with shutdown. "
                    "Remaining events: %d",
                    self._event_drain_timeout_s,
                    event_manager.event_queue.qsize(),
                )
                break
            internal_logger.debug("Waiting for %d events to process", event_manager.event_queue.qsize())
            await asyncio.sleep(0.1)
        event_manager.shutdown()

    async def execute(self, params: ExecutionParams) -> Any:
        event_manager = get_event_manager(params.session_id)
        session = self.session_manager.get_session(params.session_id)
        await self._validate_execution_params(session, params, event_manager)
        if session is None:
            raise RuntimeError("session must not be None after _validate_execution_params")

        event_manager.start()
        output = resolve_output_mode(params.output)
        use_printer = output is OutputMode.TREE
        internal_logger.debug("Using output: %s for runner: %s", output.value, params.runner_type)
        if prints_lines(output):
            event_manager.subscribe(EVENT_STREAM_SUBSCRIBER_ID, EventStreamPrinter(output))
        runner = RunnerFactory.create_runner(
            session, params.runner_type, use_printer, event_manager=event_manager, dry_run=params.mode == "dry_run",
        )
        if use_printer:
            internal_logger.debug("Starting result printer live display")
            runner.result_printer.start_live()

        try:
            await event_manager.publish_event(
                _execution_event(params.session_id, EventStatus.RUNNING, f"Starting {params.mode} execution")
            )
            executor = await self._create_executor(params, session, event_manager)
            return await self._run_executor(executor, session, runner, event_manager, params)
        except Exception as e:
            await event_manager.publish_event(
                _execution_event(params.session_id, EventStatus.FAIL, EXECUTION_FAILED, e)
            )
            internal_logger.error("Execution error in session %s: %s", params.session_id, e)
            if isinstance(e, OpticsError):
                raise
            raise OpticsError(Code.E0701, message=EXECUTION_FAILED, cause=e) from e
        finally:
            internal_logger.debug("Stopping result printer live display")
            await self._drain_events_and_shutdown(event_manager)
