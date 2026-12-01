"""OpenTelemetry spans for agent steps, after the GenAI semantic conventions' execute-tool span.

The API records nothing until a person sets up an OpenTelemetry SDK and an exporter, so no trace leaves the
machine unless they choose where it goes. Spans hold no free text: no params, typed values, screen rows or
error messages, which can carry secrets or personal data. A failure is named by its Optics code alone.
"""
from __future__ import annotations

import contextlib
from collections.abc import Iterator
from typing import Any

try:
    from opentelemetry import trace
    from opentelemetry.trace import SpanKind, Status, StatusCode
except ImportError:  # an older fastapi does not bring the API along; then no step is traced
    trace = None

_TRACER = trace.get_tracer("optics_framework") if trace else None
UNMET = "expectation_unmet"


def error_type(exc: BaseException) -> str:
    """The Optics code of ``exc``, else its ``Fail`` kind, else its class name."""
    code = getattr(exc, "code", None)
    if code:
        return str(getattr(code, "value", code))
    return getattr(exc, "kind", None) or type(exc).__qualname__


def failed(span: Any, kind: str) -> None:
    span.set_attribute("error.type", kind)
    span.set_status(Status(StatusCode.ERROR))


def _span(name: str, attributes: dict[str, Any], **kwargs: Any) -> contextlib.AbstractContextManager[Any]:
    return contextlib.nullcontext() if _TRACER is None else _traced(_TRACER, name, attributes, kwargs)


@contextlib.contextmanager
def _traced(tracer: Any, name: str, attributes: dict[str, Any], kwargs: dict[str, Any]) -> Iterator[Any]:
    # An exception's message can hold a typed value, so only its code is kept.
    with tracer.start_as_current_span(
        name, attributes=attributes, record_exception=False, set_status_on_exception=False, **kwargs,
    ) as span:
        try:
            yield span
        except Exception as exc:
            failed(span, error_type(exc))
            raise


def step_span(number: int, verb: str) -> contextlib.AbstractContextManager[Any]:
    """One agent step: an action or a check, numbered as in the session's steps."""
    return _span(f"optics.step {verb}", {"optics.step.number": number, "optics.step.verb": verb})


def tool_span(keyword: str) -> contextlib.AbstractContextManager[Any]:
    """One keyword call of a step, as an execute-tool span."""
    attributes = {"gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": keyword}
    return _span(f"execute_tool {keyword}", attributes, kind=SpanKind.INTERNAL)


def end_step(span: Any, step: Any) -> None:
    """Record how an ``agent_core.Step`` ended; a failed keyword or an unmet expectation makes it an error."""
    if span is None:
        return
    span.set_attribute("optics.step.ok", step.ok)
    span.set_attribute("optics.step.verified", step.verdict.verified)
    span.set_attribute("optics.step.checks_unmet", sum(1 for c in step.verdict.checks if not c.met))
    if step.strategy:
        span.set_attribute("optics.step.strategy", step.strategy)
    if step.error is not None:
        failed(span, error_type(step.error))
    elif step.verdict.verified == "fail":
        failed(span, UNMET)


def end_tool(span: Any, strategy: str | None, error: BaseException | None) -> None:
    if span is None:
        return
    if strategy:
        span.set_attribute("optics.strategy", strategy)
    if error is not None:
        failed(span, error_type(error))
