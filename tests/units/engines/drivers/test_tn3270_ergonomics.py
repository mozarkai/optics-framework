"""Unit tests for TN3270 ergonomics: PF keys, region/value locators, OCR guard, popup screen, plain-text API."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock
import xml.etree.ElementTree as ET

import numpy as np
import pytest

from optics_framework.api.action_keyword import ActionKeyword
from optics_framework.api.flow_control import FlowControl
from optics_framework.common.config_handler import Config, ConfigHandler, DependencyConfig
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.models import (
    ApiCollection,
    ApiData,
    ApiDefinition,
    ExpectedResultDefinition,
    PopupAction,
    PopupDetect,
    PopupRule,
    RequestDefinition,
)
from optics_framework.common.popup_guard import PopupGuard, PopupIO, PopupRun, Verdict
from optics_framework.common.runner.step_params import split_params_by_signature
from optics_framework.common.strategies import TextDetectionStrategy
from optics_framework.engines.drivers.tn3270_model import PFKey, Screen3270
from optics_framework.engines.drivers.tn3270_popup import Tn3270PopupScreen


def _build_demo_screen() -> Screen3270:
    rows, cols = 6, 60
    size = rows * cols
    fa = bytearray(size)
    dc = bytearray(size)
    zeros = bytes(size)

    def _put(r: int, c: int, attr: int, text: str) -> None:
        addr = (r - 1) * cols + (c - 1)
        fa[addr] = attr
        encoded = text.encode("cp037")
        dc[addr + 1 : addr + 1 + len(encoded)] = encoded

    _put(1, 1, 0xE0, "BANK MENU")
    _put(2, 1, 0xE0, "USER:")
    _put(2, 8, 0xC0, "ALICE   ")
    _put(3, 1, 0xE0, "PASS:")
    _put(3, 8, 0xCC, "SECRET99")  # non-display input field
    _put(5, 1, 0xE0, "F1=Inquiry  F3=Exit   PF12:Cancel")
    return Screen3270.from_planes(rows, cols, 67, False, bytes(fa), bytes(dc), zeros, zeros, zeros, model="IBM-3278-2-E", lu_name="LU1")


def test_pf_keys_xml_interactive_and_locators() -> None:
    screen = _build_demo_screen()
    assert [k.key for k in screen.pf_keys] == ["PF1", "PF3", "PF12"]
    assert [k.label for k in screen.pf_keys] == ["Inquiry", "Exit", "Cancel"]

    root = ET.fromstring(screen.to_xml())  # nosec B314
    xml_keys = root.findall(".//keys/key")
    assert [n.get("aid") for n in xml_keys] == ["PF1", "PF3", "PF12"]

    rows = screen.to_interactive_elements(compact=True)
    pf_rows = [r for r in rows if r["extra"]["class"] == "PFKey"]
    assert [r["loc"] for r in pf_rows] == ["key=Inquiry", "key=Exit", "key=Cancel"]

    by_label = screen.locate("key=Exit")
    by_aid = screen.locate("key=F3")
    by_xpath = screen.locate("//key[@aid='PF12']")
    assert len(by_label) == 1
    assert isinstance(by_label[0], PFKey)
    assert by_label[0].key == "PF3"
    assert by_aid[0] == by_label[0]
    assert len(by_xpath) == 1
    assert by_xpath[0].key == "PF12"


def test_region_and_value_locators_mask_non_display_secrets() -> None:
    screen = _build_demo_screen()

    reg = screen.locate("region=2,1,3,20")
    assert len(reg) == 1
    assert "ALICE" in reg[0].text
    assert "SECRET99" not in reg[0].text

    assert len(screen.locate("value=ALICE")) == 1
    assert screen.locate("value=SECRET99") == []

    with pytest.raises(OpticsError) as bad_bounds:
        screen.locate("region=5,1,2,10")
    assert bad_bounds.value.code == Code.E0205

    with pytest.raises(OpticsError) as bad_fmt:
        screen.locate("region=bad")
    assert bad_fmt.value.code == Code.E0205


@pytest.mark.parametrize(
    "locator",
    ["field=USERID", "label=PASSWORD", "pos=8,24", "region=1,1,2,20", "value=ALICE", "key=Exit"],
)
def test_structured_locators_bypass_ocr_and_stay_positional(locator: str) -> None:
    pos_args, kw_args = split_params_by_signature(ActionKeyword.enter_text, [locator, "hello"])
    assert pos_args == [locator, "hello"]
    assert kw_args == {}

    detector = MagicMock()
    elem_source = MagicMock()
    strategy = TextDetectionStrategy(elem_source, detector, MagicMock())
    assert strategy.can_assert(locator) is False
    assert strategy.locate(locator) is None
    assert strategy.locate_with_aoi(locator, 0, 0, 50, 50) is None
    hits, frame = strategy.check_elements([locator], visible=False, frame=np.zeros((10, 10, 3), dtype=np.uint8))
    assert hits == [False]
    assert frame is None
    detector.find_element.assert_not_called()
    detector.detect_text.assert_not_called()


def test_tn3270_popup_screen_and_key_action_in_popup_guard() -> None:
    screen = _build_demo_screen()
    normal_popup = Tn3270PopupScreen(screen.to_xml())
    assert normal_popup.readable is True
    assert normal_popup.platform == "mainframe"
    assert normal_popup.app_id == "LU1"
    assert normal_popup.has_dialog() is False
    assert normal_popup.point_of("key=Exit") is not None
    assert normal_popup.point_of("//key[@aid='PF3']") is not None
    assert normal_popup.matches(PopupDetect(resource_id="line1", xpath="//key[@aid='PF1']")) == ["resource_id", "xpath"]
    assert normal_popup.matches(PopupDetect(text_contains=["NOT_PRESENT_XYZ"])) is None

    popup_xml = (
        '<screen rows="24" cols="80" model="IBM-3278-2-E" lu_name="LU1">'
        "<fields/>"
        '<lines><line id="line6" row="6" text="BROADCAST MESSAGE - PLEASE WAIT"/><line id="line22" row="22" text="***"/></lines>'
        "</screen>"
    )
    interstitial = Tn3270PopupScreen(popup_xml)
    assert interstitial.has_dialog() is True
    rule = PopupRule(
        name="Broadcast",
        detect=PopupDetect(text_contains=["BROADCAST MESSAGE"]),
        action=PopupAction(type="key", target="ENTER"),
        then="retry_step",
    )
    assert interstitial.matches(rule.detect) == ["text_contains"]

    pressed_keys: list[str] = []
    current = {"src": popup_xml}

    def _press_key(key: str) -> None:
        pressed_keys.append(key)
        current["src"] = screen.to_xml()

    io = PopupIO(
        read_source=lambda: current["src"],
        screen_of=Tn3270PopupScreen,
        tap=lambda _t: False,
        tap_at=lambda _x, _y: None,
        back=lambda: None,
        alert=lambda _b: None,
        run_module=lambda _m: None,
        read_alert=lambda: None,
        screenshot=lambda: None,
        save_image=lambda _i, _n: None,
        save_text=lambda _t, _n: None,
        key=_press_key,
    )
    run = PopupRun(id="test1234")
    guard = PopupGuard(lambda: [rule], io, lambda: run, sleep=lambda _s: None, now=lambda: datetime.now(timezone.utc))
    guard.begin_step("assert_presence", "SIMBANK MAIN MENU")
    outcome = guard.on_failure()
    assert outcome.verdict is Verdict.HANDLED
    assert pressed_keys == ["ENTER"]


def test_invoke_api_plain_text_body_and_non_json_status(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    captured: dict = {}

    def _fake_request(method: str, url: str, **kwargs):
        captured["method"] = method
        captured["url"] = url
        captured["kwargs"] = kwargs
        resp = MagicMock()
        resp.status_code = 202
        resp.reason = "Accepted"
        resp.headers = {"Content-Type": "text/plain"}
        resp.content = b"JOB00123 SUBMITTED"
        resp.text = "JOB00123 SUBMITTED"
        resp.elapsed.total_seconds.return_value = 0.01
        resp.json.side_effect = ValueError("not JSON")
        return resp

    monkeypatch.setattr("optics_framework.api.flow_control.requests.request", _fake_request)

    jcl = "//HELLOJOB JOB (ACCT),'TEST'\n//STEP1 EXEC PGM=IEFBR14\n"
    api_data = ApiData(
        collections={
            "zosmf": ApiCollection(
                name="zosmf",
                base_url="http://localhost:10443",
                global_headers={"X-CSRF-ZOSMF-HEADER": "1"},
                apis={
                    "submit": ApiDefinition(
                        name="submit",
                        endpoint="/zosmf/restjobs/jobs",
                        request=RequestDefinition(
                            method="PUT",
                            headers={"Content-Type": "text/plain"},
                            body=jcl,
                        ),
                        expected_result=ExpectedResultDefinition(expected_status=202),
                    )
                },
            )
        }
    )
    cfg = Config(
        driver_sources=[{"tn3270": DependencyConfig(enabled=True, url="tn3270://127.0.0.1:23")}],
        elements_sources=[{"tn3270_screen": DependencyConfig(enabled=True)}],
        execution_output_path=str(tmp_path),
    )
    session = SimpleNamespace(
        config_handler=ConfigHandler(cfg),
        apis=api_data,
        elements=None,
        config=cfg,
    )
    fc = FlowControl(session=session, keyword_map={})
    res = fc.invoke_api("zosmf.submit")
    assert res["status_code"] == 202
    assert res["body"] == "JOB00123 SUBMITTED"
    assert captured["kwargs"]["data"] == jcl.encode("utf-8")
    assert "json" not in captured["kwargs"]
    har_text = (tmp_path / "api_details.har").read_text(encoding="utf-8")
    assert "text/plain" in har_text
