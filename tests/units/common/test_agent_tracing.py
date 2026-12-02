"""Unit tests for OpenTelemetry AgentSession tracing (PR #1 scope)."""

from __future__ import annotations

import asyncio
import json
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

import pytest
from opentelemetry import trace as otel_trace
from opentelemetry.sdk.trace import TracerProvider as SDKTracerProvider
from opentelemetry.sdk.trace.export import (
    BatchSpanProcessor,
    SimpleSpanProcessor,
    SpanExporter,
    SpanExportResult,
)
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import (
    Span,
    SpanContext,
    SpanKind,
    Status,
    StatusCode,
    TraceFlags,
    Tracer,
    TracerProvider,
    use_span,
)

from optics_framework.common import agent_tracing
from optics_framework.common.agent_core import Action, AgentSession, Fail
from optics_framework.common.agent_tracing import (
    ENV_TRACING_MODE,
    AgentTracer,
    GenAIAttributes,
    OpticsAttributes,
    SpanNames,
    TracingConfig,
    TracingMode,
    sanitize_text,
)
from optics_framework.common.error import Code, OpticsError

pytestmark = pytest.mark.white_box


@dataclass
class RecordedSpan:
    name: str
    kind: SpanKind | None
    context: SpanContext
    parent: SpanContext | None
    attributes: dict[str, Any] = field(default_factory=dict)
    status: Status | None = None
    exceptions: list[BaseException] = field(default_factory=list)
    ended: bool = False


class _InMemorySpan(Span):
    def __init__(self, record: RecordedSpan, on_end: Any = None) -> None:
        self._record = record
        self._on_end = on_end

    def end(self, end_time: int | None = None) -> None:
        self._record.ended = True
        if self._on_end is not None:
            self._on_end(self._record)

    def get_span_context(self) -> SpanContext:
        return self._record.context

    def set_attributes(self, attributes: dict[str, Any]) -> None:
        for k, v in attributes.items():
            self._record.attributes[k] = v

    def set_attribute(self, key: str, value: Any) -> None:
        self._record.attributes[key] = value

    def add_event(
        self, name: str, attributes: Any = None, timestamp: int | None = None
    ) -> None:
        return None

    def add_link(self, context: SpanContext, attributes: Any = None) -> None:
        return None

    def update_name(self, name: str) -> None:
        self._record.name = name

    def is_recording(self) -> bool:
        return not self._record.ended

    def set_status(
        self, status: Status | StatusCode, description: str | None = None
    ) -> None:
        if isinstance(status, Status):
            self._record.status = status
        else:
            self._record.status = Status(status, description)

    def record_exception(
        self,
        exception: BaseException,
        attributes: Any = None,
        timestamp: int | None = None,
        escaped: bool = False,
    ) -> None:
        self._record.exceptions.append(exception)


class InMemoryTracer(Tracer):
    def __init__(self, exporter: list[RecordedSpan], on_end: Any = None) -> None:
        self._exporter = exporter
        self._on_end = on_end
        self._counter = 0

    def _next_id(self) -> int:
        self._counter += 1
        return self._counter

    def start_span(
        self,
        name: str,
        context: Any = None,
        kind: SpanKind = SpanKind.INTERNAL,
        attributes: Any = None,
        links: Any = None,
        start_time: int | None = None,
        record_exception: bool = True,
        set_status_on_exception: bool = True,
    ) -> Span:
        parent_span = otel_trace.get_current_span(context)
        parent_ctx = parent_span.get_span_context() if parent_span is not None else None
        if parent_ctx is not None and parent_ctx.is_valid:
            trace_id = parent_ctx.trace_id
            parent = parent_ctx
        else:
            trace_id = 0x10000000000000000000000000000000 + self._next_id()
            parent = None
        span_ctx = SpanContext(
            trace_id=trace_id,
            span_id=self._next_id(),
            is_remote=False,
            trace_flags=TraceFlags(1),
        )
        rec = RecordedSpan(
            name=name,
            kind=kind,
            context=span_ctx,
            parent=parent,
            attributes=dict(attributes or {}),
        )
        self._exporter.append(rec)
        return _InMemorySpan(rec, on_end=self._on_end)

    @contextmanager
    def start_as_current_span(
        self,
        name: str,
        context: Any = None,
        kind: SpanKind = SpanKind.INTERNAL,
        attributes: Any = None,
        links: Any = None,
        start_time: int | None = None,
        record_exception: bool = True,
        set_status_on_exception: bool = True,
        end_on_exit: bool = True,
    ):
        span = self.start_span(
            name,
            context=context,
            kind=kind,
            attributes=attributes,
            links=links,
            start_time=start_time,
            record_exception=record_exception,
            set_status_on_exception=set_status_on_exception,
        )
        with use_span(
            span,
            end_on_exit=end_on_exit,
            record_exception=record_exception,
            set_status_on_exception=set_status_on_exception,
        ):
            yield span


class InMemoryTracerProvider(TracerProvider):
    def __init__(self, on_end: Any = None) -> None:
        self.spans: list[RecordedSpan] = []
        self._tracer = InMemoryTracer(self.spans, on_end=on_end)

    def get_tracer(
        self,
        instrumenting_module_name: str,
        instrumenting_library_version: str | None = None,
        schema_url: str | None = None,
        attributes: Any = None,
    ) -> Tracer:
        return self._tracer


def _sample_rows() -> list[dict[str, Any]]:
    return [
        {"text": "Login", "role": "button", "bounds": [10, 10, 100, 50]},
        {
            "text": "Password",
            "role": "textbox",
            "bounds": [10, 60, 200, 100],
            "act": ["input"],
        },
        {"text": "Welcome", "role": "text", "bounds": [10, 120, 200, 160]},
    ]


def _keywords() -> dict[str, Any]:
    def press_element(element: str) -> None:
        return None

    def enter_text(element: str, text: str) -> None:
        return None

    def assert_presence(
        elements: str, timeout_str: str = "5", rule: str = "any", fail: str = "False"
    ) -> bool:
        return True

    return {
        "press_element": press_element,
        "enter_text": enter_text,
        "assert_presence": assert_presence,
    }


def _make_session(
    *,
    tracer: AgentTracer | None = None,
    run_fn: Any = None,
    read_fn: Any = None,
) -> AgentSession:
    async def default_read(_png: bytes | None) -> list[dict[str, Any]]:
        return _sample_rows()

    async def default_run(
        keyword: str, params: dict[str, Any]
    ) -> tuple[Any, str | None]:
        return "done", "text"

    return AgentSession(
        read=read_fn or default_read,
        run=run_fn or default_run,
        keywords=_keywords(),
        tracer=tracer,
    )


def _patch_provider(monkeypatch: pytest.MonkeyPatch, provider: Any) -> None:
    monkeypatch.setattr(otel_trace, "get_tracer_provider", lambda: provider)
    monkeypatch.setattr(
        otel_trace, "get_tracer", lambda name, *a, **kw: provider.get_tracer(name)
    )


async def test_successful_act_emits_span(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = InMemoryTracerProvider()
    _patch_provider(monkeypatch, provider)
    session = _make_session(
        tracer=AgentTracer(TracingConfig(mode=TracingMode.BEST_EFFORT))
    )

    step = await session.act(Action("tap", target="Login"))

    assert step.ok is True
    assert len(provider.spans) == 1
    span = provider.spans[0]
    assert span.name == SpanNames.for_act("tap")
    assert span.kind == SpanKind.INTERNAL
    assert span.ended is True
    assert span.status is not None and span.status.status_code == StatusCode.OK
    assert span.attributes[GenAIAttributes.OPERATION_NAME] == "execute_tool"
    assert span.attributes[GenAIAttributes.TOOL_NAME] == "press_element"
    assert span.attributes[OpticsAttributes.OPERATION] == "act"
    assert span.attributes[OpticsAttributes.VERB] == "tap"
    assert span.attributes[OpticsAttributes.KEYWORD] == "press_element"
    assert span.attributes[OpticsAttributes.STRATEGY] == "text"
    assert span.attributes[OpticsAttributes.OK] is True
    assert span.attributes[OpticsAttributes.DURATION_MS] >= 0.0


async def test_failed_act_returning_step_records_error_attributes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = InMemoryTracerProvider()
    _patch_provider(monkeypatch, provider)

    async def failing_run(
        keyword: str, params: dict[str, Any]
    ) -> tuple[Any, str | None]:
        raise OpticsError(Code.X0201, message="Element not found on screen")

    session = _make_session(
        tracer=AgentTracer(TracingConfig(mode=TracingMode.BEST_EFFORT)),
        run_fn=failing_run,
    )
    step = await session.act(Action("tap", target="Login"))

    assert step.ok is False
    assert step.error is not None
    assert len(provider.spans) == 1
    span = provider.spans[0]
    assert span.status is not None and span.status.status_code == StatusCode.ERROR
    assert span.attributes[OpticsAttributes.OK] is False
    assert span.attributes[OpticsAttributes.ERROR_CODE] == "X0201"
    assert span.attributes[OpticsAttributes.ERROR_TYPE] == "not_found"
    assert span.attributes[OpticsAttributes.STANDARD_ERROR_TYPE] == "not_found"


async def test_successful_check_emits_span(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = InMemoryTracerProvider()
    _patch_provider(monkeypatch, provider)
    session = _make_session(
        tracer=AgentTracer(TracingConfig(mode=TracingMode.BEST_EFFORT))
    )

    step = await session.check(present=["Welcome"], timeout_s=0)

    assert step.ok is True
    assert len(provider.spans) == 1
    span = provider.spans[0]
    assert span.name == SpanNames.CHECK
    assert span.status is not None and span.status.status_code == StatusCode.OK
    assert span.attributes[GenAIAttributes.OPERATION_NAME] == "check"
    assert span.attributes[OpticsAttributes.OPERATION] == "check"
    assert span.attributes[OpticsAttributes.OK] is True
    assert span.attributes[OpticsAttributes.VERIFIED] == "pass"


async def test_failed_check_with_error_none_records_error_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = InMemoryTracerProvider()
    _patch_provider(monkeypatch, provider)
    session = _make_session(
        tracer=AgentTracer(TracingConfig(mode=TracingMode.BEST_EFFORT))
    )

    step = await session.check(present=["NonExistentText"], timeout_s=0)

    assert step.ok is False
    assert step.error is None
    assert len(provider.spans) == 1
    span = provider.spans[0]
    assert span.status is not None and span.status.status_code == StatusCode.ERROR
    assert span.attributes[OpticsAttributes.OK] is False
    assert span.attributes[OpticsAttributes.ERROR_TYPE] == "check_failed"
    assert span.attributes[OpticsAttributes.STANDARD_ERROR_TYPE] == "check_failed"


async def test_exception_during_act_records_error_and_reraises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = InMemoryTracerProvider()
    _patch_provider(monkeypatch, provider)

    async def broken_read(_png: bytes | None) -> list[dict[str, Any]]:
        raise RuntimeError("driver crashed")

    session = _make_session(
        tracer=AgentTracer(TracingConfig(mode=TracingMode.BEST_EFFORT)),
        read_fn=broken_read,
    )
    with pytest.raises(RuntimeError, match="driver crashed"):
        await session.act(Action("tap", target="Login"))

    assert len(provider.spans) == 1
    span = provider.spans[0]
    assert span.ended is True
    assert span.status is not None and span.status.status_code == StatusCode.ERROR
    assert span.attributes[OpticsAttributes.OK] is False
    assert span.attributes[OpticsAttributes.ERROR_TYPE] == "RuntimeError"


async def test_exception_during_check_records_error_and_reraises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = InMemoryTracerProvider()
    _patch_provider(monkeypatch, provider)

    async def unreadable_read(_png: bytes | None) -> None:
        return None

    session = _make_session(
        tracer=AgentTracer(TracingConfig(mode=TracingMode.BEST_EFFORT)),
        read_fn=unreadable_read,
    )
    with pytest.raises(Fail) as exc_info:
        await session.check(present=["Welcome"], timeout_s=0)

    assert exc_info.value.kind == "other"
    assert len(provider.spans) == 1
    span = provider.spans[0]
    assert span.ended is True
    assert span.status is not None and span.status.status_code == StatusCode.ERROR
    assert span.attributes[OpticsAttributes.ERROR_TYPE] == "other"


async def test_invalid_inputs_traced_as_invalid_params(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = InMemoryTracerProvider()
    _patch_provider(monkeypatch, provider)
    session = _make_session(
        tracer=AgentTracer(TracingConfig(mode=TracingMode.BEST_EFFORT))
    )

    with pytest.raises(Fail) as exc_info:
        await session.act(Action("fly", target="Login"))
    assert exc_info.value.kind == "invalid_params"

    with pytest.raises(Fail) as exc_info2:
        await session.check(present=[], absent=[])
    assert exc_info2.value.kind == "invalid_params"

    assert len(provider.spans) == 2
    assert all(
        s.attributes[OpticsAttributes.ERROR_TYPE] == "invalid_params"
        for s in provider.spans
    )


async def test_session_lost_records_error_code_and_reraises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = InMemoryTracerProvider()
    _patch_provider(monkeypatch, provider)

    async def lost_run(keyword: str, params: dict[str, Any]) -> tuple[Any, str | None]:
        raise OpticsError(Code.E0106, message="Appium session terminated")

    session = _make_session(
        tracer=AgentTracer(TracingConfig(mode=TracingMode.BEST_EFFORT)),
        run_fn=lost_run,
    )
    with pytest.raises(Fail) as exc_info:
        await session.act(Action("tap", target="Login"))

    assert exc_info.value.kind == "session_lost"
    span = provider.spans[0]
    assert span.attributes[OpticsAttributes.ERROR_CODE] == "E0106"
    assert span.attributes[OpticsAttributes.ERROR_TYPE] == "session_lost"


async def test_async_cancellation_ends_span_and_propagates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = InMemoryTracerProvider()
    _patch_provider(monkeypatch, provider)

    async def cancelled_run(
        keyword: str, params: dict[str, Any]
    ) -> tuple[Any, str | None]:
        raise asyncio.CancelledError()

    session = _make_session(
        tracer=AgentTracer(TracingConfig(mode=TracingMode.BEST_EFFORT)),
        run_fn=cancelled_run,
    )
    with pytest.raises(asyncio.CancelledError):
        await session.act(Action("tap", target="Login"))

    assert len(provider.spans) == 1
    span = provider.spans[0]
    assert span.ended is True
    assert span.status is not None and span.status.status_code == StatusCode.ERROR
    assert span.attributes[OpticsAttributes.ERROR_TYPE] == "CancelledError"


async def test_missing_opentelemetry_api_degrades_gracefully(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(agent_tracing, "otel_trace", None)
    session = _make_session(
        tracer=AgentTracer(TracingConfig(mode=TracingMode.BEST_EFFORT))
    )
    step = await session.act(Action("tap", target="Login"))
    assert step.ok is True


async def test_noop_provider_is_noop_without_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_provider(monkeypatch, otel_trace.NoOpTracerProvider())
    session = _make_session(
        tracer=AgentTracer(TracingConfig(mode=TracingMode.BEST_EFFORT))
    )
    step = await session.act(Action("tap", target="Login"))
    assert step.ok is True


async def test_preserves_parent_trace_context(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = InMemoryTracerProvider()
    _patch_provider(monkeypatch, provider)
    session = _make_session(
        tracer=AgentTracer(TracingConfig(mode=TracingMode.BEST_EFFORT))
    )

    parent_tracer = provider.get_tracer("fastmcp")
    with parent_tracer.start_as_current_span("tools/call", kind=SpanKind.SERVER):
        await session.act(Action("tap", target="Login"))
        await session.check(present=["Welcome"], timeout_s=0)

    assert len(provider.spans) == 3
    parent_span, act_span, check_span = provider.spans
    assert act_span.parent is not None
    assert act_span.parent.span_id == parent_span.context.span_id
    assert act_span.context.trace_id == parent_span.context.trace_id
    assert check_span.parent is not None
    assert check_span.parent.span_id == parent_span.context.span_id


async def test_concurrent_agent_sessions_isolate_trace_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = InMemoryTracerProvider()
    _patch_provider(monkeypatch, provider)
    parent_tracer = provider.get_tracer("fastmcp")

    async def run_branch(label: str) -> None:
        session = _make_session(
            tracer=AgentTracer(TracingConfig(mode=TracingMode.BEST_EFFORT))
        )
        with parent_tracer.start_as_current_span(
            f"parent.{label}", kind=SpanKind.SERVER
        ):
            await asyncio.sleep(0)
            await session.act(Action("tap", target="Login"))

    await asyncio.gather(run_branch("a"), run_branch("b"))

    parents = {s.name: s for s in provider.spans if s.name.startswith("parent.")}
    children = [s for s in provider.spans if s.name == SpanNames.for_act("tap")]
    assert len(parents) == 2
    assert len(children) == 2
    child_parents = {c.parent.span_id for c in children if c.parent is not None}
    assert child_parents == {
        parents["parent.a"].context.span_id,
        parents["parent.b"].context.span_id,
    }


async def test_sensitive_data_redaction_and_no_screen_text_or_params_exported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = InMemoryTracerProvider()
    _patch_provider(monkeypatch, provider)

    async def secret_fail(
        keyword: str, params: dict[str, Any]
    ) -> tuple[Any, str | None]:
        raise RuntimeError(
            "auth failed with Bearer supersecrettoken123 and password=mySecretValue!"
        )

    session = _make_session(
        tracer=AgentTracer(TracingConfig(mode=TracingMode.BEST_EFFORT)),
        run_fn=secret_fail,
    )
    await session.act(Action("type", target="Password", text="mySecretValue!"))

    span = provider.spans[0]
    serialized = json.dumps(span.attributes) + (span.status.description or "")
    assert "mySecretValue!" not in serialized
    assert "supersecrettoken123" not in serialized
    assert "Welcome" not in serialized
    assert "Password" not in serialized

    sanitized = sanitize_text(
        "https://user:topsecretpass@example.com?token=abc12345&ok=1 Bearer xyz12345"
    )
    assert "topsecretpass" not in sanitized
    assert "abc12345" not in sanitized
    assert "xyz12345" not in sanitized


async def test_tracing_init_failure_degrades_gracefully(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _BrokenTracer:
        def start_as_current_span(self, *args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("tracer init boom")

    class _BrokenProvider(TracerProvider):
        def get_tracer(self, *args: Any, **kwargs: Any) -> Any:
            return _BrokenTracer()

    _patch_provider(monkeypatch, _BrokenProvider())
    session = _make_session(
        tracer=AgentTracer(TracingConfig(mode=TracingMode.BEST_EFFORT))
    )
    step = await session.act(Action("tap", target="Login"))
    assert step.ok is True


async def test_exporter_failure_degrades_gracefully(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def failing_export(_rec: RecordedSpan) -> None:
        raise RuntimeError("exporter connection refused")

    provider = InMemoryTracerProvider(on_end=failing_export)
    _patch_provider(monkeypatch, provider)

    session = _make_session(
        tracer=AgentTracer(TracingConfig(mode=TracingMode.BEST_EFFORT))
    )
    step = await session.act(Action("tap", target="Login"))
    assert step.ok is True


async def test_tracing_explicitly_disabled_creates_no_spans(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = InMemoryTracerProvider()
    _patch_provider(monkeypatch, provider)
    monkeypatch.setenv(ENV_TRACING_MODE, "disabled")

    tracer = AgentTracer()
    assert tracer.config.mode == TracingMode.DISABLED
    session = _make_session(tracer=tracer)
    step = await session.act(Action("tap", target="Login"))
    assert step.ok is True
    assert provider.spans == []


async def test_backward_compatible_agent_session_without_tracer_arg(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(ENV_TRACING_MODE, raising=False)
    _patch_provider(monkeypatch, otel_trace.NoOpTracerProvider())
    session = _make_session()
    step = await session.act(Action("tap", target="Login"))
    assert step.ok is True


async def test_real_sdk_simple_processor_and_parent_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    exporter = InMemorySpanExporter()
    sdk_provider = SDKTracerProvider()
    sdk_provider.add_span_processor(SimpleSpanProcessor(exporter))
    _patch_provider(monkeypatch, sdk_provider)
    try:
        session = _make_session(
            tracer=AgentTracer(TracingConfig(mode=TracingMode.BEST_EFFORT))
        )
        parent_tracer = sdk_provider.get_tracer("fastmcp")
        with parent_tracer.start_as_current_span("tools/call", kind=SpanKind.SERVER):
            step = await session.act(Action("tap", target="Login"))
            assert step.ok is True

        spans = exporter.get_finished_spans()
        assert len(spans) == 2
        child, parent = spans[0], spans[1]
        assert child.name == SpanNames.for_act("tap")
        assert child.parent is not None
        assert child.parent.span_id == parent.context.span_id
        assert child.context.trace_id == parent.context.trace_id
    finally:
        sdk_provider.shutdown()


async def test_real_sdk_batch_processor_exports_spans(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    exporter = InMemorySpanExporter()
    sdk_provider = SDKTracerProvider()
    sdk_provider.add_span_processor(BatchSpanProcessor(exporter))
    _patch_provider(monkeypatch, sdk_provider)
    try:
        session = _make_session(
            tracer=AgentTracer(TracingConfig(mode=TracingMode.BEST_EFFORT))
        )
        step = await session.act(Action("tap", target="Login"))
        assert step.ok is True
        assert sdk_provider.force_flush() is True

        spans = exporter.get_finished_spans()
        assert len(spans) == 1
        assert spans[0].name == SpanNames.for_act("tap")
    finally:
        sdk_provider.shutdown()


async def test_real_sdk_simple_processor_exporter_returns_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FailureExporter(SpanExporter):
        def __init__(self) -> None:
            self.exported_names: list[str] = []

        def export(self, spans: Any) -> SpanExportResult:
            self.exported_names.extend(s.name for s in spans)
            return SpanExportResult.FAILURE

    exporter = _FailureExporter()
    sdk_provider = SDKTracerProvider()
    sdk_provider.add_span_processor(SimpleSpanProcessor(exporter))
    _patch_provider(monkeypatch, sdk_provider)
    try:
        session = _make_session(
            tracer=AgentTracer(TracingConfig(mode=TracingMode.BEST_EFFORT))
        )
        step = await session.act(Action("tap", target="Login"))
        assert step.ok is True
        assert exporter.exported_names == [SpanNames.for_act("tap")]
    finally:
        sdk_provider.shutdown()


async def test_real_sdk_simple_processor_exporter_raises_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _RaisingExporter(SpanExporter):
        def __init__(self) -> None:
            self.attempts = 0

        def export(self, spans: Any) -> SpanExportResult:
            self.attempts += 1
            raise RuntimeError("otlp collector unreachable")

    exporter = _RaisingExporter()
    sdk_provider = SDKTracerProvider()
    sdk_provider.add_span_processor(SimpleSpanProcessor(exporter))
    _patch_provider(monkeypatch, sdk_provider)
    try:
        session = _make_session(
            tracer=AgentTracer(TracingConfig(mode=TracingMode.BEST_EFFORT))
        )
        step = await session.act(Action("tap", target="Login"))
        assert step.ok is True
        assert exporter.attempts == 1
    finally:
        sdk_provider.shutdown()


async def test_real_sdk_exception_with_secret_never_leaks_to_optics_span(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    exporter = InMemorySpanExporter()
    sdk_provider = SDKTracerProvider()
    sdk_provider.add_span_processor(SimpleSpanProcessor(exporter))
    _patch_provider(monkeypatch, sdk_provider)
    try:

        async def secret_crash(_png: bytes | None) -> list[dict[str, Any]]:
            raise RuntimeError("driver crashed with Bearer tok123456")

        session = _make_session(
            tracer=AgentTracer(TracingConfig(mode=TracingMode.BEST_EFFORT)),
            read_fn=secret_crash,
        )
        parent_tracer = sdk_provider.get_tracer("qa.parent")
        with parent_tracer.start_as_current_span(
            "parent.workflow", kind=SpanKind.SERVER
        ):
            with pytest.raises(RuntimeError, match="tok123456"):
                await session.act(Action("tap", target="Login"))

        spans = exporter.get_finished_spans()
        assert len(spans) == 2
        optics_span, parent_span = spans[0], spans[1]
        assert optics_span.name == SpanNames.for_act("tap")
        assert optics_span.parent is not None
        assert optics_span.parent.span_id == parent_span.context.span_id
        assert optics_span.context.trace_id == parent_span.context.trace_id
        assert optics_span.status.status_code == StatusCode.ERROR
        assert optics_span.status.description == "RuntimeError"
        assert len(optics_span.events) == 0
        serialized = json.dumps(dict(optics_span.attributes or {})) + (
            optics_span.status.description or ""
        )
        assert "tok123456" not in serialized
    finally:
        sdk_provider.shutdown()


async def test_real_fastmcp_parent_child_on_optics_error_does_not_leak_secret(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastmcp import Client
    from optics_framework.common import expose_api
    from optics_framework.common.agent_core import keyword_catalog
    from optics_framework.helper import mcp_server

    exporter = InMemorySpanExporter()
    sdk_provider = SDKTracerProvider()
    sdk_provider.add_span_processor(SimpleSpanProcessor(exporter))
    _patch_provider(monkeypatch, sdk_provider)

    sid = "sec-mcp-session"
    monkeypatch.setattr(mcp_server, "_caller", lambda: "sec-client")

    async def read_ok(_png: bytes | None) -> list[dict[str, Any]]:
        return _sample_rows()

    async def run_secret_err(
        keyword: str, params: dict[str, Any]
    ) -> tuple[Any, str | None]:
        raise OpticsError(Code.E0106, message="session lost Bearer tok123456")

    async def no_shot() -> bytes:
        return b""

    async def fake_end(_sid: str) -> None:
        return None

    monkeypatch.setattr(expose_api, "delete_session", fake_end)
    keywords = keyword_catalog(mcp_server._keyword_functions(), coordinates=True)
    agent = AgentSession(read_ok, run_secret_err, keywords)
    monkeypatch.setitem(
        mcp_server._STATES, sid, mcp_server._Slot(agent, no_shot, owner="sec-client")
    )
    monkeypatch.setitem(expose_api.session_manager.sessions, sid, object())
    try:
        async with Client(mcp_server.build_server("core")) as client:
            reply = await client.call_tool(
                "tap", {"target": "Login", "session_id": sid}, raise_on_error=False
            )
            assert reply.is_error is True

        spans = exporter.get_finished_spans()
        optics_spans = [s for s in spans if s.name == SpanNames.for_act("tap")]
        assert len(optics_spans) == 1
        child = optics_spans[0]
        assert child.parent is not None
        assert child.status.status_code == StatusCode.ERROR
        assert child.status.description == "session_lost: E0106"
        assert len(child.events) == 0
        for s in spans:
            blob = (
                json.dumps(dict(s.attributes or {}))
                + (s.status.description or "")
                + "".join(
                    json.dumps(dict(ev.attributes or {})) + ev.name for ev in s.events
                )
            )
            assert "tok123456" not in blob
    finally:
        sdk_provider.shutdown()


async def test_real_fastmcp_unexpected_exception_sanitized_in_reply_spans_and_logs(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from fastmcp import Client
    from optics_framework.common import expose_api
    from optics_framework.common.agent_core import keyword_catalog
    from optics_framework.helper import mcp_server

    exporter = InMemorySpanExporter()
    sdk_provider = SDKTracerProvider()
    sdk_provider.add_span_processor(SimpleSpanProcessor(exporter))
    _patch_provider(monkeypatch, sdk_provider)

    sid = "sec-mcp-unexpected"
    monkeypatch.setattr(mcp_server, "_caller", lambda: "sec-client")

    async def read_crash(_png: bytes | None) -> list[dict[str, Any]]:
        raise RuntimeError("driver crashed with Bearer tok123456")

    async def run_ok(keyword: str, params: dict[str, Any]) -> tuple[Any, str | None]:
        return "ok", "text"

    async def no_shot() -> bytes:
        return b""

    keywords = keyword_catalog(mcp_server._keyword_functions(), coordinates=True)
    agent = AgentSession(read_crash, run_ok, keywords)
    monkeypatch.setitem(
        mcp_server._STATES, sid, mcp_server._Slot(agent, no_shot, owner="sec-client")
    )
    monkeypatch.setitem(expose_api.session_manager.sessions, sid, object())
    try:
        with caplog.at_level("ERROR", logger="optics.internal"):
            async with Client(mcp_server.build_server("core")) as client:
                reply = await client.call_tool(
                    "tap", {"target": "Login", "session_id": sid}, raise_on_error=False
                )
        assert reply.is_error is True
        reply_text = "\n".join(getattr(c, "text", "") for c in reply.content)
        assert "Unexpected RuntimeError while executing tool." in reply_text
        assert "tok123456" not in reply_text

        assert any("RuntimeError" in rec.getMessage() for rec in caplog.records)
        assert all("tok123456" not in rec.getMessage() for rec in caplog.records)

        spans = exporter.get_finished_spans()
        optics_spans = [s for s in spans if s.name == SpanNames.for_act("tap")]
        assert len(optics_spans) == 1
        assert optics_spans[0].status.status_code == StatusCode.ERROR
        assert optics_spans[0].status.description == "RuntimeError"
        assert len(optics_spans[0].events) == 0
        for s in spans:
            assert all(ev.name != "exception" for ev in s.events)
            blob = (
                json.dumps(dict(s.attributes or {}))
                + (s.status.description or "")
                + "".join(
                    json.dumps(dict(ev.attributes or {})) + ev.name for ev in s.events
                )
            )
            assert "tok123456" not in blob
    finally:
        sdk_provider.shutdown()


async def test_mcp_guarded_preserves_timeout_and_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from optics_framework.common import expose_api
    from optics_framework.common.agent_core import keyword_catalog
    from optics_framework.helper import mcp_server

    sid = "sec-mcp-timeout-cancel"
    monkeypatch.setattr(mcp_server, "_caller", lambda: "sec-client")

    async def read_ok(_png: bytes | None) -> list[dict[str, Any]]:
        return _sample_rows()

    async def run_ok(keyword: str, params: dict[str, Any]) -> tuple[Any, str | None]:
        return "ok", "text"

    async def no_shot() -> bytes:
        return b""

    keywords = keyword_catalog(mcp_server._keyword_functions(), coordinates=True)
    agent = AgentSession(read_ok, run_ok, keywords)
    monkeypatch.setitem(
        mcp_server._STATES, sid, mcp_server._Slot(agent, no_shot, owner="sec-client")
    )
    monkeypatch.setitem(expose_api.session_manager.sessions, sid, object())

    async def raise_timeout(_sid: str, _slot: Any) -> Any:
        raise TimeoutError("timed out")

    reply = await mcp_server._guarded(sid, raise_timeout)
    assert reply.is_error is True
    assert "Did not finish in" in reply.content[0].text

    async def raise_cancel(_sid: str, _slot: Any) -> Any:
        raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        await mcp_server._guarded(sid, raise_cancel)
