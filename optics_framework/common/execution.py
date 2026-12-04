from uuid import uuid4
import asyncio
import contextvars
import os
import json
import inspect
from abc import ABC, abstractmethod
from typing import Optional, List, Any, Callable
from pydantic import BaseModel, Field, ConfigDict
from optics_framework.common.session_manager import SessionManager, Session, SessionOwnedElsewhere
from optics_framework.common.runner.keyword_register import keyword_not_found
from optics_framework.common.runner.printers import TreeResultPrinter, TerminalWidthProvider, NullResultPrinter
from optics_framework.common.runner.event_stream import (
    EVENT_STREAM_SUBSCRIBER_ID, EventStreamPrinter, OutputMode, prints_lines, resolve_output_mode,
)
from optics_framework.common.runner.test_runnner import TestRunner, PytestRunner, Runner, KeywordRunner, heal_extra, pop_heal
from optics_framework.common.logging_config import LoggerContext, internal_logger
from optics_framework.common.models import TestCaseNode
from optics_framework.common.error import OpticsError, Code, explain
from optics_framework.common.utils import _is_list_type
from optics_framework.api.keywords import build_keywords
from optics_framework.common.events import EntityType, Event, EventManager, EventStatus, get_event_manager

NO_TEST_CASES_LOADED = "No test cases loaded"
EXECUTION_FAILED = "Execution failed"

class ExecutionParams(BaseModel):
    """Execution parameters with Pydantic validation."""
    model_config = ConfigDict(arbitrary_types_allowed=True)
    session_id: str = Field(default_factory=lambda: str(uuid4()))
    mode: str
    keyword: Optional[str] = None
    params: List[str] = Field(default_factory=list)
    # test_cases, modules, elements, apis are now part of Session
    runner_type: str = "test_runner"
    output: OutputMode = OutputMode.AUTO
    sync_state: bool = True


class Executor(ABC):
    """Abstract base class for execution strategies."""
    @abstractmethod
    async def execute(self, session: Session, runner: Runner) -> None:
        pass


class BatchExecutor(Executor):
    """Executes batch test cases."""

    def __init__(self, test_case: Optional[TestCaseNode], event_manager: EventManager):
        self.test_case = test_case
        self.event_manager = event_manager
        if not self.test_case:
            raise OpticsError(Code.E0702, message="Test case is required")

    async def execute(self, session: Session, runner: Runner) -> None:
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

        try:
            status = EventStatus.NOT_RUN
            message = "No test case to execute"
            if self.test_case:
                await runner.run_all()
                all_passed = all(
                    tc.status == "PASS" for tc in runner.result_printer.test_state.values())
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


class DryRunExecutor(Executor):
    """Performs dry run of test cases."""

    def __init__(self, test_case: Optional[TestCaseNode], event_manager: EventManager):
        self.test_case = test_case
        self.event_manager = event_manager
        if not self.test_case:
            raise OpticsError(Code.E0702, message="Test case is required")

    async def execute(self, session: Session, runner: Runner) -> None:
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


def _deserialize_single_param(param_value: str, param_type: Any) -> Any:
    """Deserialize one param when its type is a list; otherwise return as-is."""
    if param_type is None or not _is_list_type(param_type):
        return param_value
    try:
        parsed = json.loads(param_value)
        return parsed if isinstance(parsed, list) else param_value
    except (json.JSONDecodeError, TypeError):
        return param_value


def _deserialize_params(method: Callable[..., Any], params: List[str]) -> List[Any]:
    """
    Deserialize parameters based on method signature.
    JSON-encoded lists are deserialized back to Python lists.

    Args:
        method: The keyword method
        params: List of string parameters

    Returns:
        List of deserialized parameters
    """
    sig = inspect.signature(method)
    param_types = [p.annotation for p in sig.parameters.values() if p.name != "self"]
    return [
        _deserialize_single_param(params[i], param_types[i] if i < len(param_types) else None)
        for i in range(len(params))
    ]


async def _run_keyword_in_thread(
    session: Session, method: Callable[..., Any], params: List[Any]
) -> Any:
    begin_busy = getattr(session, "begin_busy", None)
    end_busy = getattr(session, "end_busy", None)
    if begin_busy is None or end_busy is None:
        return await asyncio.to_thread(method, *params)
    begin_busy()
    loop = asyncio.get_running_loop()
    ctx = contextvars.copy_context()

    def _run_tracked() -> Any:
        try:
            return ctx.run(method, *params)
        finally:
            end_busy()

    try:
        fut = loop.run_in_executor(None, _run_tracked)
    except BaseException:
        end_busy()
        raise
    return await fut


class KeywordExecutor(Executor):
    """Executes a single keyword."""

    def __init__(self, keyword: str, params: List[str], event_manager: EventManager):
        self.keyword = keyword
        self.params = params
        self.event_manager = event_manager

    async def execute(self, session: Session, runner: Runner) -> Any:
        """Run one keyword and return its result.

        On an AI self-heal the return is a dict {result, healed, heal_summary,
        suggested_steps} instead of the bare result. The ``"result"`` key mirrors
        ``expose_api.KEY_RESULT``; this lower layer shouldn't import the HTTP module.
        """
        event_manager = self.event_manager
        method = runner.keyword_map.get("_".join(self.keyword.split()).lower())
        result = None
        if method:
            try:
                # Deserialize parameters based on method signature
                deserialized_params = _deserialize_params(method, self.params)
                async with session.keyword_lock:
                    result = await _run_keyword_in_thread(session, method, deserialized_params)
                    heal_info = pop_heal(runner.keyword_map)
            except Exception as e:
                await event_manager.publish_event(Event(
                    entity_type=EntityType.KEYWORD,
                    entity_id=session.session_id,
                    name=self.keyword,
                    status=EventStatus.FAIL,
                    **_failure_fields(e, session.session_id, "Keyword execution failed"),
                ))
                if isinstance(e, OpticsError):
                    raise
                raise OpticsError(Code.E0401, message="Keyword execution failed", cause=e) from e
            extra = {"session_id": session.session_id}
            if heal_info:
                extra.update(heal_extra(heal_info, heal_info.get("suggested_steps", [])))
            await event_manager.publish_event(Event(
                entity_type=EntityType.KEYWORD,
                entity_id=session.session_id,
                name=self.keyword,
                status=EventStatus.PASS,
                message="Keyword executed successfully",
                extra=extra,
            ))
            if heal_info:
                return {
                    "result": result,
                    "healed": True,
                    "heal_summary": heal_info["summary"],
                    "suggested_steps": heal_info.get("suggested_steps", []),
                }
            return result
        else:
            error = keyword_not_found(self.keyword, runner.keyword_map)
            await event_manager.publish_event(Event(
                entity_type=EntityType.KEYWORD,
                entity_id=session.session_id,
                name=self.keyword,
                status=EventStatus.FAIL,
                **_failure_fields(error, session.session_id),
            ))
            raise error


class RunnerFactory:
    """Creates runners with dependency injection."""
    @staticmethod
    def create_runner(
        session: Session,
        runner_type: str,
        use_printer: bool,
        event_manager: EventManager
    ) -> Runner:

        keyword_map = build_keywords(session, device=session.driver is not None).keyword_map

        if runner_type == "test_runner":
            result_printer = TreeResultPrinter.get_instance(
                TerminalWidthProvider()) if use_printer else NullResultPrinter()
            runner = TestRunner(
                session, keyword_map, result_printer, event_manager=event_manager
            )
        elif runner_type == "pytest":
            runner = PytestRunner(
                session, keyword_map, event_manager=event_manager
            )
        elif runner_type == "keyword_runner":
            runner = KeywordRunner(keyword_map)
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
            return BatchExecutor(test_case=session.test_cases, event_manager=event_manager)
        if params.mode == "dry_run":
            return DryRunExecutor(test_case=session.test_cases, event_manager=event_manager)
        if params.mode == "keyword":
            return await self._create_keyword_executor(params, event_manager)
        await event_manager.publish_event(
            _execution_event(params.session_id, EventStatus.ERROR, f"Unknown mode: {params.mode}")
        )
        raise OpticsError(Code.E0702, message=f"Unknown mode: {params.mode}")

    async def _create_keyword_executor(
        self, params: ExecutionParams, event_manager: EventManager
    ) -> Executor:
        """Create KeywordExecutor; publish errors and raise if keyword missing or creation fails."""
        if not params.keyword:
            await event_manager.publish_event(
                _execution_event(params.session_id, EventStatus.ERROR, "Keyword mode requires a keyword")
            )
            raise OpticsError(Code.E0403, message="Keyword mode requires a keyword")
        try:
            return KeywordExecutor(params.keyword, params.params, event_manager=event_manager)
        except Exception as e:
            await event_manager.publish_event(
                _execution_event(params.session_id, EventStatus.ERROR, "Failed to create keyword executor", e)
            )
            raise OpticsError(Code.E0401, message="Failed to create keyword executor", cause=e) from e

    async def _run_executor(
        self,
        executor: Executor,
        session: Session,
        runner: Runner,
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

    def _sync_state(self, session_id: str, *, raise_on_error: bool) -> None:
        sync_state = getattr(self.session_manager, "sync_state", None)
        if sync_state is None:
            return
        try:
            sync_state(session_id)
        except Exception as sync_err:
            if raise_on_error:
                raise
            internal_logger.warning("Best-effort state sync failed for %s: %s", session_id, sync_err)

    def _start_event_monitoring(
        self, params: ExecutionParams, event_manager: EventManager
    ) -> bool:
        event_manager.start()
        output = resolve_output_mode(params.output)
        use_printer = output is OutputMode.TREE
        internal_logger.debug("Using output: %s for runner: %s", output.value, params.runner_type)
        if prints_lines(output):
            event_manager.subscribe(EVENT_STREAM_SUBSCRIBER_ID, EventStreamPrinter(output))
        return use_printer

    async def _cleanup_execution(
        self,
        session: Session,
        runner: Any,
        event_manager: EventManager,
        params: ExecutionParams,
        *,
        busy_started: bool,
        event_manager_started: bool,
        execution_succeeded: bool,
    ) -> None:
        try:
            if not execution_succeeded:
                self._sync_state(params.session_id, raise_on_error=False)
            if runner is not None and getattr(runner, "result_printer", None):
                internal_logger.debug("Stopping result printer live display")
            if event_manager_started:
                await self._drain_events_and_shutdown(event_manager)
            if execution_succeeded and params.sync_state:
                self._sync_state(params.session_id, raise_on_error=True)
        finally:
            if busy_started:
                end_busy = getattr(session, "end_busy", None)
                if end_busy is not None:
                    end_busy()

    async def execute(self, params: ExecutionParams) -> Any:
        event_manager = get_event_manager(params.session_id)
        session = self.session_manager.get_session(params.session_id)
        await self._validate_execution_params(session, params, event_manager)
        if session is None:
            raise RuntimeError("session must not be None after _validate_execution_params")

        busy_started = False
        event_manager_started = False
        runner = None
        execution_succeeded = False
        result: Any = None
        try:
            begin_busy = getattr(session, "begin_busy", None)
            if begin_busy is not None:
                begin_busy()
                busy_started = True
            store = getattr(self.session_manager, "store", None)
            if store is not None and not store.renew_lease(
                params.session_id,
                self.session_manager.instance_id,
                self.session_manager.lease_ttl,
            ):
                raise SessionOwnedElsewhere(params.session_id)
            use_printer = self._start_event_monitoring(params, event_manager)
            event_manager_started = True
            runner_type = "keyword_runner" if params.mode == "keyword" else params.runner_type

            with LoggerContext(params.session_id):
                runner = RunnerFactory.create_runner(
                    session, runner_type, use_printer, event_manager=event_manager
                )
                if getattr(runner, "result_printer", None) and use_printer:
                    internal_logger.debug("Starting result printer live display")
                    runner.result_printer.start_live()
                await event_manager.publish_event(
                    _execution_event(params.session_id, EventStatus.RUNNING, f"Starting {params.mode} execution")
                )
                executor = await self._create_executor(params, session, event_manager)
                result = await self._run_executor(executor, session, runner, event_manager, params)
                execution_succeeded = True
        except Exception as e:
            if event_manager_started:
                await event_manager.publish_event(
                    _execution_event(params.session_id, EventStatus.FAIL, EXECUTION_FAILED, e)
                )
            internal_logger.error("Execution error in session %s: %s", params.session_id, e)
            if isinstance(e, OpticsError):
                raise
            raise OpticsError(Code.E0701, message=EXECUTION_FAILED, cause=e) from e
        finally:
            await self._cleanup_execution(
                session,
                runner,
                event_manager,
                params,
                busy_started=busy_started,
                event_manager_started=event_manager_started,
                execution_succeeded=execution_succeeded,
            )
        return result
