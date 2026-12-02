"""Vendor-independent OpenTelemetry API instrumentation for AgentSession."""

from __future__ import annotations

import os
import re
import time
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from optics_framework.common.logging_config import internal_logger, mask_secrets

try:
    from opentelemetry import trace as otel_trace
    from opentelemetry.trace import SpanKind, Status, StatusCode
except ImportError:  # pragma: no cover - optional when [mcp] extra is not installed
    otel_trace = None  # type: ignore[assignment]
    SpanKind = None  # type: ignore[assignment,misc]
    Status = None  # type: ignore[assignment,misc]
    StatusCode = None  # type: ignore[assignment,misc]

INSTRUMENTATION_NAME = "optics_framework.agent"
ENV_TRACING_MODE = "OPTICS_AGENT_TRACING"

_DISABLED_VALUES = frozenset({"0", "false", "off", "no", "disabled"})

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]+")
_BEARER_RE = re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{6,}")
_TOKEN_PREFIX_RE = re.compile(
    r"\b(?:sk|pk|ghp|gho|ghu|ghs|glpat|xox[baprs]|AKIA)-[A-Za-z0-9_-]{8,}|\bAKIA[0-9A-Z]{16}\b"
)
_KV_SECRET_RE = re.compile(
    r"(?i)\b(password|passwd|pwd|passcode|pin|otp|secret|token|api_?key|auth(?:orization)?|credential)\s*[:=]\s*([^\s,;'\"]+)"
)


class TracingMode(StrEnum):
    """Execution tracing modes for AgentSession."""

    DISABLED = "disabled"
    BEST_EFFORT = "best_effort"


class SpanNames:
    """Isolated span naming conventions for Optics agent operations."""

    ACT_PREFIX = "optics.agent.act"
    CHECK = "optics.agent.check"

    @classmethod
    def for_act(cls, verb: str) -> str:
        clean = (verb or "unknown").strip().lower() or "unknown"
        return f"{cls.ACT_PREFIX}.{clean}"


class GenAIAttributes:
    """Isolated GenAI semantic convention attribute keys."""

    OPERATION_NAME = "gen_ai.operation.name"
    TOOL_NAME = "gen_ai.tool.name"
    SYSTEM = "gen_ai.system"


class OpticsAttributes:
    """Isolated Optics-specific telemetry attribute keys."""

    OPERATION = "optics.operation"
    VERB = "optics.agent.verb"
    KEYWORD = "optics.agent.keyword"
    STRATEGY = "optics.agent.strategy"
    DURATION_MS = "optics.agent.duration_ms"
    OK = "optics.agent.ok"
    VERIFIED = "optics.agent.verified"
    STEP_INDEX = "optics.agent.step_index"
    ERROR_CODE = "optics.error.code"
    ERROR_TYPE = "optics.error.type"
    STANDARD_ERROR_TYPE = "error.type"


ALLOWED_ATTRIBUTE_KEYS: frozenset[str] = frozenset(
    {
        GenAIAttributes.OPERATION_NAME,
        GenAIAttributes.TOOL_NAME,
        GenAIAttributes.SYSTEM,
        OpticsAttributes.OPERATION,
        OpticsAttributes.VERB,
        OpticsAttributes.KEYWORD,
        OpticsAttributes.STRATEGY,
        OpticsAttributes.DURATION_MS,
        OpticsAttributes.OK,
        OpticsAttributes.VERIFIED,
        OpticsAttributes.STEP_INDEX,
        OpticsAttributes.ERROR_CODE,
        OpticsAttributes.ERROR_TYPE,
        OpticsAttributes.STANDARD_ERROR_TYPE,
    }
)


def sanitize_text(text: str | None, *, max_len: int = 256) -> str:
    """Redact secrets, credentials, tokens and control characters from telemetry strings."""
    if not text:
        return ""
    cleaned = mask_secrets(str(text))
    cleaned = _BEARER_RE.sub(lambda m: f"{m.group(1)} ****", cleaned)
    cleaned = _TOKEN_PREFIX_RE.sub("****", cleaned)
    cleaned = _KV_SECRET_RE.sub(lambda m: f"{m.group(1)}=****", cleaned)
    cleaned = _CONTROL_CHARS_RE.sub(" ", cleaned).strip()
    if len(cleaned) > max_len:
        return cleaned[: max_len - 3] + "..."
    return cleaned


def filter_attributes(raw: dict[str, Any]) -> dict[str, str | int | float | bool]:
    """Keep only allowlisted scalar attributes, sanitizing any string values."""
    filtered: dict[str, str | int | float | bool] = {}
    for key, value in raw.items():
        if key not in ALLOWED_ATTRIBUTE_KEYS or value is None:
            continue
        if isinstance(value, bool):
            filtered[key] = value
        elif isinstance(value, (int, float)):
            filtered[key] = value
        elif isinstance(value, str):
            sanitized = sanitize_text(value)
            if sanitized:
                filtered[key] = sanitized
    return filtered


@dataclass(frozen=True)
class TracingConfig:
    """Configuration for AgentSession OpenTelemetry tracing."""

    mode: TracingMode = TracingMode.BEST_EFFORT

    @classmethod
    def from_env(cls) -> "TracingConfig":
        raw = os.environ.get(ENV_TRACING_MODE, "").strip().lower()
        mode = (
            TracingMode.DISABLED if raw in _DISABLED_VALUES else TracingMode.BEST_EFFORT
        )
        return cls(mode=mode)


@dataclass
class _SpanHandle:
    """Active operation state across start, execution, and finish."""

    started_ns: float
    span_cm: AbstractContextManager[Any] | None = None
    span: Any = None
    attrs: dict[str, str | int | float | bool] = field(default_factory=dict)


class AgentTracer:
    """Vendor-independent OpenTelemetry tracer for AgentSession."""

    def __init__(self, config: TracingConfig | None = None) -> None:
        self.config = config or TracingConfig.from_env()

    def _get_tracer(self) -> Any:
        if otel_trace is None:
            return None
        return otel_trace.get_tracer(INSTRUMENTATION_NAME)

    def start_operation(
        self, operation: str, span_name: str, initial_attrs: dict[str, Any]
    ) -> _SpanHandle | None:
        """Start an OpenTelemetry span for an AgentSession operation; returns None when disabled."""
        if self.config.mode == TracingMode.DISABLED:
            return None

        attrs = filter_attributes(initial_attrs)
        tracer = self._get_tracer()
        if tracer is None:
            return _SpanHandle(started_ns=time.perf_counter(), attrs=attrs)

        try:
            kind = SpanKind.INTERNAL if SpanKind is not None else None
            kwargs: dict[str, Any] = {
                "attributes": attrs,
                "record_exception": False,
                "set_status_on_exception": False,
            }
            if kind is not None:
                kwargs["kind"] = kind
            span_cm = tracer.start_as_current_span(span_name, **kwargs)
            span = span_cm.__enter__()
        except Exception as exc:
            internal_logger.warning(
                f"OpenTelemetry span start failed (best-effort): {sanitize_text(str(exc))}"
            )
            return _SpanHandle(started_ns=time.perf_counter(), attrs=attrs)

        return _SpanHandle(
            started_ns=time.perf_counter(),
            span_cm=span_cm,
            span=span,
            attrs=attrs,
        )

    def finish_operation(
        self,
        handle: _SpanHandle | None,
        *,
        ok: bool,
        final_attrs: dict[str, Any] | None = None,
        error_type: str | None = None,
        error_code: str | None = None,
        error_description: str | None = None,
        exc_info: tuple[Any, BaseException, Any] | None = None,
    ) -> None:
        """Finalize span attributes/status and end the span."""
        if handle is None:
            return

        duration_ms = round((time.perf_counter() - handle.started_ns) * 1000.0, 3)
        merged = {
            **handle.attrs,
            **(final_attrs or {}),
            OpticsAttributes.DURATION_MS: duration_ms,
            OpticsAttributes.OK: ok,
        }
        if error_type:
            merged[OpticsAttributes.ERROR_TYPE] = error_type
            merged[OpticsAttributes.STANDARD_ERROR_TYPE] = error_type
        if error_code:
            merged[OpticsAttributes.ERROR_CODE] = error_code

        clean_attrs = filter_attributes(merged)
        span = handle.span

        if span is not None:
            try:
                if getattr(span, "is_recording", lambda: True)():
                    for key, value in clean_attrs.items():
                        span.set_attribute(key, value)
                    if Status is not None and StatusCode is not None:
                        if ok:
                            span.set_status(Status(StatusCode.OK))
                        else:
                            desc = sanitize_text(
                                error_description or error_type or "step failed"
                            )
                            span.set_status(Status(StatusCode.ERROR, desc))
            except Exception as exc:
                internal_logger.warning(
                    f"OpenTelemetry span attribute/status update failed: {sanitize_text(str(exc))}"
                )

        if handle.span_cm is not None:
            try:
                # Always exit without exc_info so OTel never overwrites sanitized status or records raw exceptions.
                handle.span_cm.__exit__(None, None, None)
            except Exception as exc:
                internal_logger.warning(
                    f"OpenTelemetry span end failed: {sanitize_text(str(exc))}"
                )


def resolve_agent_tracer(tracer: AgentTracer | None = None) -> AgentTracer:
    """Return the given tracer or build one from the current environment configuration."""
    return tracer if tracer is not None else AgentTracer()
