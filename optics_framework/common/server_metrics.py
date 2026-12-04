"""Prometheus metrics for ``optics serve`` and HTTP ``optics mcp`` at ``/metrics``, from the optional ``metrics`` extra."""
import time
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from typing import Any, Callable, Optional

from fastapi import FastAPI, Request, Response, status
from starlette.middleware import Middleware

from optics_framework.common import keyword_outcome
from optics_framework.common.error import OpticsError

try:
    from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, Counter, Gauge, Histogram, generate_latest
    from prometheus_client import ProcessCollector
except ImportError:  # the extra is optional; /metrics then says how to install it
    CollectorRegistry = None  # type: ignore[assignment,misc]

METRICS_PATH = "/metrics"
INSTALL_HINT = "Prometheus metrics need the metrics extra: pip install 'optics-framework[metrics]'"
UNMATCHED_ROUTE = "unmatched"
OTHER_METHOD = "other"
# the server keeps any verb a client sends, so labels are taken only from this set to stay bounded
HTTP_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"})
# a keyword drives a device, so its buckets run from a quick tap to a long wait
KEYWORD_BUCKETS = (0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 120, 300)
HTTP_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60)


class _Instruments:
    def __init__(self, open_sessions: Callable[[], int], version: str) -> None:
        self.registry = CollectorRegistry()
        ProcessCollector(registry=self.registry)
        Gauge("optics_build_info", "The running optics-framework version.", ["version"],
              registry=self.registry).labels(version=version).set(1)
        Gauge("optics_sessions_open", "Sessions this process holds now.",
              registry=self.registry).set_function(open_sessions)
        self.http_requests = Histogram(
            "optics_http_request_duration_seconds",
            "Time from a request to the start of its response, by route template, method and status code.",
            ["route", "method", "status"], buckets=HTTP_BUCKETS, registry=self.registry,
        )
        self.keywords = Histogram(
            "optics_keyword_duration_seconds",
            "Time a keyword ran, fallbacks included, by keyword and result (pass, fail or error).",
            ["keyword", "result"], buckets=KEYWORD_BUCKETS, registry=self.registry,
        )
        self.located = Counter(
            "optics_keyword_located_total",
            "Keywords that found their element, by the locate strategy that found it (XPath, Text, OCR, Image).",
            ["keyword", "strategy"], registry=self.registry,
        )


_instruments: Optional[_Instruments] = None


def keyword_result(error: Optional[BaseException], silent: Optional[str] = None) -> str:
    """``fail`` is an Optics error such as element-not-found; ``error`` is anything the framework did not expect."""
    if error is None:
        # an error logged without a raise fails the keyword, as MCP and live report it (E0401)
        return "fail" if silent else "pass"
    return "fail" if isinstance(error, OpticsError) else "error"


@contextmanager
def observe_keyword(keyword: str) -> Iterator[None]:
    """Time one keyword run and count the strategy that found its element; does nothing without the extra.

    ``keyword`` must be a registered keyword name, so a caller's typo cannot grow the label set.
    """
    instruments, outer = _instruments, keyword_outcome.current()
    started = time.perf_counter()
    error: Optional[BaseException] = None
    # an outer capture (the MCP server's) keeps its outcome, so the run is read from it instead of a nested one
    own_capture = instruments is not None and outer is None
    with keyword_outcome.capture() if own_capture else nullcontext(outer) as outcome:
        try:
            yield
        except BaseException as e:
            error = e
            raise
        finally:
            if instruments is not None:
                result = keyword_result(error, outcome.silent if outcome is not None else None)
                instruments.keywords.labels(keyword=keyword, result=result).observe(time.perf_counter() - started)
                if result == "pass" and outcome is not None and outcome.strategy:
                    instruments.located.labels(keyword=keyword, strategy=outcome.strategy).inc()


class _RequestTimer:
    """Pure ASGI, so streamed responses (SSE) pass through untouched; a stream is timed to its first byte."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http" or _instruments is None:
            await self.app(scope, receive, send)
            return
        instruments, started, responded = _instruments, time.perf_counter(), False

        def observe(status_code: int) -> None:
            method = scope["method"] if scope["method"] in HTTP_METHODS else OTHER_METHOD
            instruments.http_requests.labels(route=_route_template(scope), method=method,
                                             status=str(status_code)).observe(time.perf_counter() - started)

        async def timed_send(message: Any) -> None:
            nonlocal responded
            if message["type"] == "http.response.start":
                responded = True
                observe(message["status"])
            await send(message)

        try:
            await self.app(scope, receive, timed_send)
        except Exception:
            # the outer error middleware answers 500 without passing through timed_send
            if not responded:
                observe(500)
            raise


def _route_template(scope: Any) -> str:
    """The route template, never the raw path: session ids must not become label values."""
    route = scope.get("route")  # FastAPI's route
    if route is not None:
        return route.path
    # a plain Starlette route (the HTTP MCP server's) leaves only its endpoint; one without path params is its template
    if "endpoint" in scope and not scope.get("path_params"):
        return scope["path"]
    return UNMATCHED_ROUTE


def request_timer() -> Middleware:
    """The request timer of ``add_metrics``, for the middleware list of an app that is not FastAPI (HTTP MCP)."""
    return Middleware(_RequestTimer)


async def serve_metrics(_request: Request) -> Response:
    """The ``/metrics`` endpoint; with the extra missing it answers 501 with the install command."""
    if _instruments is None:
        return Response(INSTALL_HINT, status_code=status.HTTP_501_NOT_IMPLEMENTED, media_type="text/plain")
    return Response(generate_latest(_instruments.registry), media_type=CONTENT_TYPE_LATEST)


def add_metrics(app: FastAPI, open_sessions: Callable[[], int], version: str) -> None:
    """Serve ``/metrics``; with the extra missing it answers 501 with the install command."""
    global _instruments
    if CollectorRegistry is not None and _instruments is None:
        _instruments = _Instruments(open_sessions, version)
    app.add_middleware(_RequestTimer)
    app.get(METRICS_PATH, include_in_schema=False)(serve_metrics)
