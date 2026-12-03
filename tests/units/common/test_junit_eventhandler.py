from __future__ import annotations

import json
import xml.etree.ElementTree as ET  # nosec B405

import pytest

from optics_framework.common.Junit_eventhandler import (
    JUnitHandlerRegistry,
    get_junit_handler_registry,
)
from optics_framework.common.config_handler import Config
from optics_framework.common.events import Event, EventStatus, get_event_manager
from optics_framework.common.models import TestCaseNode as CaseNode
from optics_framework.common.runner.test_runnner import PytestRunner
from optics_framework.common.session_manager import SessionManager


def _config(output_dir, json_log=False, json_path=None):
    """A minimal Config pointing JUnit output at a tmp dir."""
    config = Config(execution_output_path=str(output_dir), json_log=json_log)
    if json_path is not None:
        config.json_path = str(json_path)
    return config


def _tc_event(session_id, tc_id, name, status):
    return Event(
        entity_type="test_case",
        entity_id=tc_id,
        name=name,
        status=status,
        extra={"session_id": session_id},
    )


async def _run_testcase(handler, session_id, tc_id, name):
    """Drive a RUNNING -> PASS test-case pair through the handler."""
    await handler.on_event(_tc_event(session_id, tc_id, name, EventStatus.RUNNING))
    await handler.on_event(_tc_event(session_id, tc_id, name, EventStatus.PASS))


@pytest.mark.parametrize("custom_path", [False, True], ids=["default", "configured-alias"])
async def test_active_sessions_keep_separate_reports(tmp_path, custom_path):
    path = tmp_path / ("events.json" if custom_path else "logs.json")
    alias_dir = tmp_path / "alias"
    alias_dir.mkdir()
    first_path = path if custom_path else None
    second_path = alias_dir / ".." / path.name if custom_path else None
    sessions = SessionManager()
    try:
        first = sessions.create_session(_config(tmp_path, True, first_path), None, None, None, None)
        second = sessions.create_session(_config(alias_dir / "..", True, second_path), None, None, None, None)
        for session_id, name in [(first, "Checkout"), (second, "Sign in")]:
            events = get_event_manager(session_id)
            events.start()
            await events.publish_event(_tc_event(session_id, name, name, EventStatus.RUNNING))
            await events.publish_event(_tc_event(session_id, name, name, EventStatus.PASS))
            await events.event_queue.join()
    finally:
        sessions.terminate_all()

    other_path = path.with_stem(f"{path.stem}_{second}")
    for log_path, name in [(path, "Checkout"), (other_path, "Sign in")]:
        records = json.loads(log_path.read_text(encoding="utf-8"))
        assert [(record["name"], record["status"]) for record in records] == [(name, "RUNNING"), (name, "PASS")]
    for xml_path, name in [
        (tmp_path / "junit_output.xml", "Checkout"),
        (tmp_path / f"junit_output_{second}.xml", "Sign in"),
    ]:
        report = ET.parse(xml_path)
        assert [case.get("name") for case in report.findall(".//testcase")] == [name]


async def test_pytest_preserves_report_from_a_session_that_closed_first(tmp_path, monkeypatch):
    import tempfile

    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    sessions = SessionManager()
    try:
        first = sessions.create_session(_config(tmp_path), None, None, None, None)
        second = sessions.create_session(_config(tmp_path), CaseNode(name="Sign in"), None, None, None)
        handler = get_junit_handler_registry().get_handler(first)
        await _run_testcase(handler, first, "checkout", "Checkout")
        sessions.terminate_session(first)
        first_path = tmp_path / "junit_output.xml"
        first_report = first_path.read_bytes()

        runner = PytestRunner(sessions.get_session(second), {}, get_event_manager(second))
        await runner.run_all()

        assert first_path.read_bytes() == first_report
        second_path = tmp_path / f"junit_output_{second}.xml"
        assert second_path.is_file()
    finally:
        sessions.terminate_all()

    report = ET.parse(second_path)
    assert [case.get("name") for case in report.findall(".//testcase")] == ["Sign in"]


class TestKeywordFailureMessage:
    async def test_failed_keyword_records_reason_on_kw_element(self, tmp_path):
        registry = JUnitHandlerRegistry()
        sid = "kwfail"
        registry.setup_junit_for_session(sid, _config(tmp_path))
        handler = registry.get_handler(sid)

        await handler.on_event(Event(
            entity_type="test_case", entity_id="tc-1", name="TC",
            status=EventStatus.RUNNING, extra={"session_id": sid}))
        await handler.on_event(Event(
            entity_type="module", entity_id="mod-1", name="Mod",
            status=EventStatus.RUNNING, parent_id="tc-1",
            extra={"session_id": sid}))
        reason = "Keyword not found: Bogus Keyword. Did you mean 'Launch App'?"
        await handler.on_event(Event(
            entity_type="keyword", entity_id="kw-1", name="Bogus Keyword",
            status=EventStatus.FAIL, message=reason, parent_id="mod-1",
            extra={"session_id": sid}))
        registry.cleanup_session(sid)

        root = ET.parse(tmp_path / "junit_output.xml").getroot()
        failed = [e for e in root.iter("kw") if e.get("name") == "Bogus Keyword"]
        assert failed
        assert "Did you mean 'Launch App'" in (failed[0].get("message") or "")


class TestDetectedErrorsBeforeTestCaseEvents:
    async def test_detected_error_reaches_report_when_all_cases_pass(self, tmp_path):
        registry = JUnitHandlerRegistry()
        sid = "allpass"
        registry.setup_junit_for_session(sid, _config(tmp_path))
        handler = registry.get_handler(sid)

        handler.add_detected_errors(sid, [{
            "error_code": "ERR_SESSION",
            "severity": "high",
            "match_string": "session expired",
            "description": "Session expired banner",
        }])
        await _run_testcase(handler, sid, "tc-1", "Login")
        await _run_testcase(handler, sid, "tc-2", "Checkout")
        registry.cleanup_session(sid)

        root = ET.parse(tmp_path / "junit_output.xml").getroot()
        suites = root.findall("testsuite")
        assert len(suites) == 1
        suite = suites[0]
        assert suite.get("tests") == "3"
        assert suite.get("failures") == "1"

        cases = {tc.get("name"): tc for tc in suite.iter("testcase")}
        assert set(cases) == {"on-screen-error-detection", "Login", "Checkout"}
        failures = cases["on-screen-error-detection"].findall("failure")
        assert len(failures) == 1
        assert failures[0].get("type") == "OnScreenError"
        assert failures[0].get("message").startswith("ERR_SESSION | high")
        assert cases["Login"].find("failure") is None
        assert cases["Checkout"].find("failure") is None
