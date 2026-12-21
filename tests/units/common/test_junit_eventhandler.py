from __future__ import annotations

import xml.etree.ElementTree as ET  # nosec B405

import pytest


from optics_framework.common import locator_health
from optics_framework.common.Junit_eventhandler import (
    JUnitHandlerRegistry,
)
from optics_framework.common.config_handler import Config
from optics_framework.common.events import Event, EventStatus
from optics_framework.common.keyword_outcome import LocatorUse, Missed
from optics_framework.common.models import ElementData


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


async def test_junit_writes_fallback_rescues_and_sanitizes_control_bytes(tmp_path):
    ElementData().add_element("pin", "@:TopSecret42")
    registry = JUnitHandlerRegistry()
    sid = "fallback"
    registry.setup_junit_for_session(sid, _config(tmp_path))
    handler = registry.get_handler(sid)
    await handler.on_event(_tc_event(sid, "tc-1", "TC Fallback", EventStatus.RUNNING))
    await handler.on_event(Event(
        entity_type="module", entity_id="mod-1", name="Mod", status=EventStatus.RUNNING,
        parent_id="tc-1", extra={"session_id": sid},
    ))
    rescued = locator_health.step_extra([
        LocatorUse("sign_in", "css=#new\x00", 2, 2, (Missed("css=#TopSecret42", 1, "E0201", 1.25),)),
    ])
    await handler.on_event(Event(
        entity_type="keyword", entity_id="kw-1", name="Press Element", status=EventStatus.PASS,
        parent_id="mod-1", extra={"session_id": sid, **rescued},
    ))
    await handler.on_event(_tc_event(sid, "tc-1", "TC Fallback", EventStatus.PASS))
    registry.cleanup_session(sid)

    root = ET.parse(tmp_path / "junit_output.xml").getroot()  # nosec B314
    kw = next(e for e in root.iter("kw") if e.get("name") == "Press Element")
    assert kw.get("fallback") == "true"
    fb = kw.find("fallback")
    assert fb is not None
    assert (fb.get("element"), fb.get("locator"), fb.get("position"), fb.get("of")) == ("sign_in", "css=#new\ufffd", "2", "2")
    missed = fb.find("missed")
    assert missed is not None
    assert "TopSecret42" not in (missed.get("locator") or "")
    assert (missed.get("position"), missed.get("code"), missed.get("time")) == ("1", "E0201", "1.250")


async def test_a_secret_formed_by_masking_another_is_still_masked(tmp_path):
    # Masking is not idempotent: masking "alpha" in "alphabeta" forms the registered
    # secret "****beta", so every masking stage must run even when cleanup changed nothing.
    ElementData().add_element("a", "@:alpha")
    ElementData().add_element("b", "@:****beta")
    registry = JUnitHandlerRegistry()
    sid = "formed"
    registry.setup_junit_for_session(sid, _config(tmp_path))
    handler = registry.get_handler(sid)
    await handler.on_event(_tc_event(sid, "tc-1", "TC Formed", EventStatus.RUNNING))
    await handler.on_event(Event(
        entity_type="module", entity_id="mod-1", name="Mod", status=EventStatus.RUNNING,
        parent_id="tc-1", extra={"session_id": sid}))
    await handler.on_event(Event(
        entity_type="keyword", entity_id="kw-1", name="Press Element", status=EventStatus.FAIL,
        message="alphabeta", parent_id="mod-1", extra={"session_id": sid}))
    await handler.on_event(_tc_event(sid, "tc-1", "TC Formed", EventStatus.PASS))
    registry.cleanup_session(sid)

    root = ET.parse(tmp_path / "junit_output.xml").getroot()  # nosec B314
    kw = next(e for e in root.iter("kw") if e.get("name") == "Press Element")
    assert kw.get("message") == "****"
