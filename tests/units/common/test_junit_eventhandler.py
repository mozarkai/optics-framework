from __future__ import annotations

import json
import xml.etree.ElementTree as ET  # nosec B405

import pytest


from optics_framework.common.Junit_eventhandler import (
    JUnitHandlerRegistry,
)
from optics_framework.common.config_handler import Config
from optics_framework.common.events import Event, EventStatus
from optics_framework.common import keyword_outcome
from optics_framework.common.models import ElementData
from optics_framework.common.runner.printers import NullResultPrinter
from optics_framework.common.runner.test_runnner import TestRunner as _TestRunner
from tests.units.fakes import FakeSession, RecordingEvents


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


class TestCharactersXmlCannotHold:
    """A step's text can carry terminal colour codes or control bytes; the report must still be written."""

    @staticmethod
    async def _report_with(tmp_path, text):
        registry = JUnitHandlerRegistry()
        sid = "illegal"
        registry.setup_junit_for_session(sid, _config(tmp_path))
        handler = registry.get_handler(sid)
        await handler.on_event(_tc_event(sid, "tc-1", f"TC {text}", EventStatus.RUNNING))
        await handler.on_event(Event(
            entity_type="module", entity_id="mod-1", name="Mod", status=EventStatus.RUNNING,
            parent_id="tc-1", extra={"session_id": sid}))
        await handler.on_event(Event(
            entity_type="keyword", entity_id="kw-1", name="Press Element", status=EventStatus.FAIL,
            message=f"tap failed: {text}", parent_id="mod-1", args=[text], logs=[f"log {text}"],
            extra={"session_id": sid, "healed": "true", "heal_summary": f"healed {text}", "heal_steps": "[]"}))
        await handler.on_event(_tc_event(sid, "tc-1", f"TC {text}", EventStatus.FAIL))
        registry.cleanup_session(sid)
        return ET.parse(tmp_path / "junit_output.xml").getroot()

    @pytest.mark.parametrize(("text", "shown"), [
        pytest.param("\x1b[31mno element\x1b[0m", "no element", id="colour codes"),
        pytest.param("a\x00b", "a�b", id="NUL"),
        pytest.param("a\x07\x0bb", "a��b", id="bell and vertical tab"),
        pytest.param("a\ud800b", "a�b", id="lone surrogate"),
        pytest.param("a\ufffe\uffffb", "a��b", id="noncharacters"),
        pytest.param("a\r\nb\tc", "a\r\nb\tc", id="carriage return, newline and tab"),
        pytest.param("café ✓ 漢字 😀", "café ✓ 漢字 😀", id="text XML can hold"),
    ])
    async def test_the_report_is_written_with_what_xml_can_hold(self, tmp_path, text, shown):
        root = await self._report_with(tmp_path, text)
        kw = next(e for e in root.iter("kw") if e.get("name") == "Press Element")
        assert kw.get("message") == f"tap failed: {shown}"
        assert [e.text for e in kw.iter("arg")] == [shown]
        assert [e.text for e in kw.iter("log")] == [f"log {shown}"]
        assert kw.find("heal").get("summary") == f"healed {shown}"
        assert [e.get("name") for e in root.iter("testcase")] == [f"TC {shown}"]

    @pytest.mark.parametrize(("secret", "text"), [
        pytest.param("abc123SECRET", "abc123\x1b[31mSECRET\x1b[0m", id="split by a colour code"),
        pytest.param("abc\x07SECRET", "abc\x07SECRET", id="holding a control byte"),
        pytest.param("abc\x07SECRET", "abc\x1b[31m\x07SECRET\x1b[0m", id="holding a control byte and split by a colour code"),
        pytest.param("abc\U0001f600SECRET", "abc\ud83d\ude00SECRET", id="holding a character written as a surrogate pair"),
        pytest.param("abc\ufffdSECRET", "abc\x07SECRET", id="holding the character a control byte is replaced with"),
    ])
    async def test_a_secret_stays_masked_in_what_the_report_writes(self, tmp_path, secret, text):
        ElementData().add_element("pin", f"@:{secret}")
        root = await self._report_with(tmp_path, text)
        kw = next(e for e in root.iter("kw") if e.get("name") == "Press Element")
        written = [kw.get("message"), kw.find("heal").get("summary"),
                   *(e.text for e in kw.iter("arg")), *(e.text for e in kw.iter("log"))]
        assert not any("SECRET" in value for value in written), written


@pytest.mark.parametrize("with_lookups", [True, False], ids=["with-lookup-rows", "timing-rows-only"])
async def test_timing_rows_for_lookup_click_cpu_and_reused_ocr(tmp_path, with_lookups):
    registry = JUnitHandlerRegistry()
    sid = "timing"
    registry.setup_junit_for_session(sid, _config(tmp_path))
    handler = registry.get_handler(sid)
    await handler.on_event(_tc_event(sid, "tc-1", "TC", EventStatus.RUNNING))
    await handler.on_event(Event(entity_type="module", entity_id="mod-1", name="Mod",
                                 status=EventStatus.RUNNING, parent_id="tc-1", extra={"session_id": sid}))
    await handler.on_event(Event(
        entity_type="keyword", entity_id="kw-1", name="Press Element", status=EventStatus.PASS,
        parent_id="mod-1", extra={"session_id": sid,
                                  **({"lookup_times": json.dumps({"Text": 1.0, "OCR": 0.2})} if with_lookups else {}),
                                  "timing_times": json.dumps({"lookup": 1.1, "click": 0.05, "cpu": 0.3,
                                                              "ocr_reused": 0.2, "ocr_overlap": 0.15})}))
    await handler.on_event(_tc_event(sid, "tc-1", "TC", EventStatus.PASS))
    registry.cleanup_session(sid)
    root = ET.parse(tmp_path / "junit_output.xml").getroot()
    kw = next(e for e in root.iter("kw") if e.get("name") == "Press Element")
    assert {e.get("strategy"): e.get("time") for e in kw.findall("lookup")} == (
        {"Text": "1.000", "OCR": "0.200"} if with_lookups else {})
    assert {e.get("phase"): e.get("time") for e in kw.findall("timing")} == {
        "lookup": "1.100", "click": "0.050", "cpu": "0.300", "ocr_reused": "0.200", "ocr_overlap": "0.150"}


async def test_runner_timing_reaches_the_junit_rows(tmp_path):
    def press_element(element):
        keyword_outcome.current().timing.add_lookup(1.1)
        keyword_outcome.current().timing.add_click(0.05)
        keyword_outcome.reused_ocr(0.2, 0.15)

    events = RecordingEvents()
    runner = _TestRunner(FakeSession({"T": ["M"]}, {"M": [("Press Element", ["Pay"])]}),
                        {"press_element": press_element}, NullResultPrinter(), events)
    await runner.run_all()

    registry = JUnitHandlerRegistry()
    registry.setup_junit_for_session("s1", _config(tmp_path))
    handler = registry.get_handler("s1")
    for event in events.events:
        await handler.on_event(event)
    registry.cleanup_session("s1")

    root = ET.parse(tmp_path / "junit_output.xml").getroot()
    kw = next(e for e in root.iter("kw") if e.get("name") == "Press Element")
    rows = {e.get("phase"): float(e.get("time")) for e in kw.findall("timing")}
    assert rows["lookup"] == 1.1
    assert rows["click"] == 0.05
    assert rows["ocr_reused"] == 0.2
    assert rows["ocr_overlap"] == 0.15
    assert rows["cpu"] >= 0
