from __future__ import annotations

import json
import xml.etree.ElementTree as ET  # nosec B405


from optics_framework.common.Junit_eventhandler import (
    JUnitHandlerRegistry,
)
from optics_framework.common.config_handler import Config
from optics_framework.common.events import Event, EventStatus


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


async def test_report_keeps_failure_and_arguments_with_invalid_xml_characters(tmp_path):
    registry = JUnitHandlerRegistry()
    sid = "xml"
    registry.setup_junit_for_session(sid, _config(tmp_path, json_log=True))
    handler = registry.get_handler(sid)
    case = _tc_event(sid, "tc", "Case\ufffe", EventStatus.RUNNING)
    await handler.on_event(case)
    await handler.on_event(Event(
        entity_type="module", entity_id="mod", name="Module",
        status=EventStatus.RUNNING, parent_id="tc",
    ))
    await handler.on_event(Event(
        entity_type="keyword", entity_id="kw", name="Enter Text",
        status=EventStatus.FAIL, parent_id="mod", message="Failed\t<&>\n\r\x1b",
        args=["a\x00b\ud800"], logs=["Log\x0b\x07\r\n\té😀"],
    ))
    await handler.on_event(case.model_copy(update={
        "status": EventStatus.FAIL, "message": "Failed\t<&>\n\r\x1b",
    }))
    registry.cleanup_session(sid)

    root = ET.parse(tmp_path / "junit_output.xml").getroot()
    failure = root.find(".//failure")
    keyword = root.find(".//kw/kw")
    assert root.find(".//testcase").get("name") == r"Case\ufffe"
    assert failure.get("message") == "Failed\t<&>\n\r" + r"\x1b"
    assert failure.text == failure.get("message")
    assert keyword.get("message") == failure.get("message")
    assert keyword.findtext("arguments/arg") == r"a\x00b\ud800"
    assert keyword.findtext("log") == r"Log\x0b\x07" + "\r\n\té😀"

    events = json.loads((tmp_path / "logs.json").read_text(encoding="utf-8"))
    assert events[2]["args"] == ["a\x00b\ud800"]
