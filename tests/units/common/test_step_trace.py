import asyncio
import importlib.util
import sys

import pytest

pytest.importorskip("fastmcp")
pytest.importorskip("opentelemetry.sdk")

from fastmcp import Client
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind, StatusCode

from optics_framework.common import expose_api, step_trace
from optics_framework.common.agent_core import Action, AgentSession, Fail, keyword_catalog
from optics_framework.common.error import Code, OpticsError
from optics_framework.helper import mcp_server

SID = "5d0e8c2a-3f41-4b7e-9a6c-1e2f3a4b5c6d"
SECRET = "hunter2-secret"


@pytest.fixture(scope="module")
def exporter():
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    trace.set_tracer_provider(provider)
    yield exporter
    # The provider stays global for the run; shut it down so later tests' spans stop reaching this exporter.
    provider.shutdown()
    exporter.clear()


@pytest.fixture
def spans(exporter):
    exporter.clear()
    yield exporter
    exporter.clear()


class _Screen:
    """A screen of compact rows; ``fail`` makes every keyword raise it."""

    def __init__(self, rows):
        self.rows, self.fail = rows, None

    async def read(self, _png):
        return [dict(row, extra=dict(row["extra"])) for row in self.rows]

    async def run(self, keyword, params):
        if self.fail:
            raise self.fail
        return None, "XPath"


def _row(text, cls, act=("tap",), hint=""):
    extra = {"class": cls, **({"hint": hint} if hint else {})}
    return {"text": text, "act": list(act), "bounds": [0, 0, 10, 10], "loc": f'//{cls}[@name="{hint or text}"]', "extra": extra}


@pytest.fixture
def screen(monkeypatch, fake_time):
    async def no_screenshot():
        raise AssertionError("the test screen has no screenshot")

    monkeypatch.setattr(mcp_server, "_caller", lambda: "client")
    monkeypatch.setattr(expose_api, "delete_session", lambda _sid: asyncio.sleep(0))
    monkeypatch.setattr(expose_api.session_manager, "terminate_session", lambda _sid: None)
    screen = _Screen([_row("Calendar", "window"), _row("Add Event", "button")])
    agent = AgentSession(screen.read, screen.run, keyword_catalog(mcp_server._keyword_functions(), coordinates=True))
    monkeypatch.setitem(mcp_server._STATES, SID, mcp_server._Slot(agent, no_screenshot, owner="client"))
    monkeypatch.setitem(expose_api.session_manager.sessions, SID, object())
    return screen


def _call(tool, args):
    async def go():
        async with Client(mcp_server.build_server("core")) as client:
            return await client.call_tool(tool, args, raise_on_error=False)

    return asyncio.run(go())


def _named(spans, name, kind=SpanKind.INTERNAL):
    found = [s for s in spans.get_finished_spans() if s.name == name and s.kind is kind]
    assert len(found) == 1, [s.name for s in spans.get_finished_spans()]
    return found[0]


def test_a_tap_is_a_step_span_holding_its_keyword_inside_the_mcp_tool_call(screen, spans):
    _call("tap", {"target": "Add Event"})

    call = _named(spans, "tools/call tap", SpanKind.SERVER)
    step, tool = _named(spans, "optics.step tap"), _named(spans, "execute_tool press_element")
    assert step.parent.span_id == call.context.span_id
    assert tool.parent.span_id == step.context.span_id
    assert tool.attributes["gen_ai.operation.name"] == "execute_tool"
    assert tool.attributes["gen_ai.tool.name"] == "press_element"
    assert tool.attributes["optics.strategy"] == "XPath"
    assert step.attributes["optics.step.number"] == 1
    assert step.attributes["optics.step.ok"] is True
    assert step.status.status_code is StatusCode.UNSET


def test_a_failed_keyword_names_its_optics_code_on_the_step_and_the_call(screen, spans):
    screen.fail = OpticsError(Code.E0201, "Add Event was not found")

    _call("tap", {"target": "Add Event"})

    for name in ("optics.step tap", "execute_tool press_element"):
        span = _named(spans, name)
        assert span.status.status_code is StatusCode.ERROR
        assert span.attributes["error.type"] == "E0201"
    assert _named(spans, "optics.step tap").attributes["optics.step.ok"] is False


def test_an_unmet_check_is_an_error_step(screen, spans):
    _call("check", {"present": ["Saved"], "timeout_s": 0})

    step = _named(spans, "optics.step check")
    assert step.status.status_code is StatusCode.ERROR
    assert step.attributes["error.type"] == "expectation_unmet"
    assert step.attributes["optics.step.checks_unmet"] == 1


def test_a_lost_session_still_ends_its_step_span_with_the_recorded_step(screen, spans):
    screen.fail = OpticsError(Code.E0106, "the session is gone")

    _call("tap", {"target": "Add Event"})

    step = _named(spans, "optics.step tap")
    assert step.status.status_code is StatusCode.ERROR
    assert step.attributes["error.type"] == "E0106"
    assert step.attributes["optics.step.ok"] is False
    assert step.attributes["optics.step.verified"] == "fail"
    assert "optics.step.checks_unmet" in step.attributes


def test_no_span_holds_a_typed_password_or_any_error_message(screen, spans):
    screen.rows.append(_row("", "text_field", act=("tap", "input"), hint="Password"))
    _call("type_text", {"target": "Password", "text": SECRET})
    for code in (Code.E0201, Code.E0106):  # a failed step, then a lost session, which raises through both spans
        screen.fail = OpticsError(code, f"no field took {SECRET}")
        _call("type_text", {"target": "Password", "text": SECRET})

    finished = spans.get_finished_spans()
    errors = [s.attributes.get("error.type") for s in finished if s.name == "optics.step type"]
    assert errors == [None, "E0201", "E0106"]
    for span in finished:
        if span.name.startswith(("optics.step", "execute_tool")):
            assert SECRET not in str(dict(span.attributes))
            assert not span.events
            assert span.status.description is None


def test_an_unknown_verb_is_refused_inside_a_span_that_does_not_name_it(screen, spans):
    agent = mcp_server._STATES[SID].session
    acting = agent.act(Action(SECRET))
    with pytest.raises(Fail):
        asyncio.run(acting)

    step = _named(spans, "optics.step unknown")
    assert step.attributes["optics.step.verb"] == "unknown"
    assert step.status.status_code is StatusCode.ERROR


@pytest.fixture
def without_opentelemetry(monkeypatch):
    """A fresh copy of step_trace loaded where the OpenTelemetry API cannot be imported."""
    monkeypatch.setitem(sys.modules, "opentelemetry", None)
    monkeypatch.setitem(sys.modules, "opentelemetry.trace", None)
    spec = importlib.util.find_spec(step_trace.__name__)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_a_keyword_still_runs_without_opentelemetry(without_opentelemetry):
    ran = []
    with without_opentelemetry.step_span(1, "tap") as step, without_opentelemetry.tool_span("press_element") as tool:
        ran.append("press_element")
        without_opentelemetry.end_tool(tool, "XPath", None)
    without_opentelemetry.end_step(step, None)

    assert ran == ["press_element"]
