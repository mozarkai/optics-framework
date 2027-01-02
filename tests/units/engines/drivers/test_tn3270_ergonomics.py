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
from optics_framework.common.strategies import StrategyManager, TextDetectionStrategy
from optics_framework.engines.drivers.tn3270_model import CELL_H, CELL_W, PFKey, Screen3270
from optics_framework.engines.drivers.tn3270_popup import Tn3270PopupScreen
from optics_framework.engines.drivers.tn3270_transport import resolve_model_geometry
from optics_framework.engines.elementsources.tn3270_screen import Tn3270Screen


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
    tn_source = Tn3270Screen()
    mgr = StrategyManager(tn_source, detector, MagicMock())
    ocr_strategy = TextDetectionStrategy(tn_source, detector, mgr)
    assert ocr_strategy.can_assert(locator) is False
    hits, frame = ocr_strategy.check_elements([locator], visible=False, frame=np.zeros((10, 10, 3), dtype=np.uint8))
    assert hits == [False]
    assert frame is None
    web_source = MagicMock()
    web_source.NAME = "playwright_page_source"
    web_mgr = StrategyManager(web_source, detector, MagicMock())
    assert TextDetectionStrategy(web_source, detector, web_mgr).can_assert(locator) is True


def _screen_xml(rows: dict[int, str]) -> str:
    lines = "".join(f'<line id="line{row}" row="{row}" text="{text}"/>' for row, text in rows.items())
    return f'<screen rows="24" cols="80"><fields/><lines>{lines}</lines></screen>'


@pytest.mark.parametrize(("rows", "waits"), [
    pytest.param({5: "READY", 6: "***"}, True, id="tso"),
    pytest.param({1: "Q DISK", 24: f"{'':60}MORE...   VMSYS1"}, True, id="vm-more"),
    pytest.param({1: "Q DISK", 24: f"{'':60}HOLDING   VMSYS1"}, True, id="vm-holding"),
    pytest.param({3: "3  VIEW STOCK HOLDINGS", 24: "PF3=EXIT"}, False, id="a-menu-of-holdings"),
    pytest.param({10: "MORE... SEE PF1", 24: "PF1=HELP"}, False, id="more-in-the-text"),
    pytest.param({24: f"{'':60}RUNNING   VMSYS1"}, False, id="vm-running"),
])
def test_only_a_terminal_that_waits_for_a_key_declares_a_popup(rows: dict[int, str], waits: bool) -> None:
    assert Tn3270PopupScreen(_screen_xml(rows)).has_dialog() is waits


def test_tn3270_popup_screen_and_key_action_in_popup_guard() -> None:
    screen = _build_demo_screen()
    normal_popup = Tn3270PopupScreen(screen.to_xml())
    assert normal_popup.has_dialog() is False
    assert normal_popup.point_of("XPATH=//field[@id='r2c9']") is not None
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
    tapped_targets: list[str] = []
    tapped_points: list[tuple[int, int]] = []
    current = {"src": popup_xml}

    def _press_key(key: str) -> None:
        pressed_keys.append(key)
        current["src"] = screen.to_xml()

    current["src"] = screen.to_xml()
    pf_rule = PopupRule(
        name="ExitLegend",
        detect=PopupDetect(xpath="//key[@aid='PF3']"),
        action=PopupAction(type="tap", target="key=Exit"),
        then="retry_step",
    )
    pf_screen_after = _build_demo_screen().to_xml().replace("PF3", "DONE")
    io_pf = PopupIO(
        read_source=lambda: current["src"],
        screen_of=Tn3270PopupScreen,
        tap=lambda t: (tapped_targets.append(t), current.__setitem__("src", pf_screen_after), True)[-1],
        tap_at=lambda x, y: tapped_points.append((x, y)),
        back=lambda: None,
        alert=lambda _b: None,
        run_module=lambda _m: None,
        read_alert=lambda: None,
        screenshot=lambda: None,
        save_image=lambda _i, _n: None,
        save_text=lambda _t, _n: None,
        key=_press_key,
    )
    pf_guard = PopupGuard(lambda: [pf_rule], io_pf, lambda: PopupRun(id="pf1"), sleep=lambda _s: None, now=lambda: datetime.now(timezone.utc))
    pf_guard.begin_step("press_element", "USER:")
    assert pf_guard.on_failure().verdict is Verdict.HANDLED
    assert tapped_targets == ["key=Exit"]
    assert tapped_points == []


def test_model_geometry_pairing_bbox_and_punctuation_text_edge_cases() -> None:
    assert resolve_model_geometry("IBM-3278-3-E") == (32, 80, "IBM-3278-3-E")
    assert resolve_model_geometry("IBM-3279-4-E") == (43, 80, "IBM-3279-4-E")
    assert resolve_model_geometry("IBM-3278-5-E") == (27, 132, "IBM-3278-5-E")
    assert resolve_model_geometry("IBM-DYNAMIC") == (24, 80, "IBM-DYNAMIC")

    rows, cols = 4, 40
    size = rows * cols
    fa, dc, zeros = bytearray(size), bytearray(size), bytes(size)

    def _put(r: int, c: int, attr: int, text: str) -> None:
        addr = (r - 1) * cols + (c - 1)
        fa[addr] = attr
        enc = text.encode("cp037")
        dc[addr + 1 : addr + 1 + len(enc)] = enc

    # Caption at (1, 1) has NO same-row input; must NOT steal (2, 18) which belongs to (2, 10).
    _put(1, 1, 0xE0, "HEADER")
    _put(1, 18, 0xC0, "        ")
    _put(2, 10, 0xE0, "AMOUNT:")
    _put(2, 18, 0xC0, "        ")
    _put(3, 1, 0xE0, "   ")  # blank spaces

    scr = Screen3270.from_planes(rows, cols, 0, False, bytes(fa), bytes(dc), zeros, zeros, zeros)
    amt = scr.locate("label=AMOUNT")
    assert len(amt) == 1
    assert amt[0].row == 2
    assert amt[0].col == 19
    assert scr.locate("...") == []

    region = scr.locate("region=1,1,3,10")[0]
    (x1, y1), (x2, y2) = region.bbox(cols, CELL_W, CELL_H)
    assert (x1, y1, x2, y2) == (0, 0, 10 * CELL_W, 3 * CELL_H)


def test_invoke_api_plain_text_body_and_non_json_status(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    captured: dict = {}

    def _fake_request(_session, method: str, url: str, **kwargs):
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

    monkeypatch.setattr("requests.Session.request", _fake_request)

    jcl = "//HELLOJOB JOB (ACCT),'TEST'\n//STEP1 EXEC PGM=IEFBR14\n"
    api_data = ApiData(
        collections={
            "zosmf": ApiCollection(
                name="zosmf",
                base_url="http://localhost:10443",
                global_headers={"Authorization": "Bearer TOP_SECRET_TOKEN", "X-CSRF-ZOSMF-HEADER": "1"},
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
                    ),
                    "json_str": ApiDefinition(
                        name="json_str",
                        endpoint="/zosmf/restjobs/json",
                        request=RequestDefinition(
                            method="POST",
                            headers={"Content-Type": "application/json", "X-API-Key": "KEY123"},
                            body="hello-json",
                        ),
                        expected_result=ExpectedResultDefinition(expected_status=202),
                    ),
                    "default_no_ct": ApiDefinition(
                        name="default_no_ct",
                        endpoint="/zosmf/restjobs/default",
                        request=RequestDefinition(
                            method="POST",
                            headers={},
                            body="hello-default",
                        ),
                        expected_result=ExpectedResultDefinition(expected_status=202),
                    ),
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

    fc.invoke_api("zosmf.json_str")
    assert captured["kwargs"]["data"] == b'"hello-json"'
    assert captured["kwargs"]["headers"]["Content-Type"] == "application/json"

    fc.invoke_api("zosmf.default_no_ct")
    assert captured["kwargs"]["data"] == b'"hello-default"'
    assert captured["kwargs"]["headers"]["Content-Type"] == "application/json"

    har_text = (tmp_path / "api_details.har").read_text(encoding="utf-8")
    log_text = (tmp_path / "api_details.log").read_text(encoding="utf-8")
    assert "text/plain" in har_text
    assert "TOP_SECRET_TOKEN" not in har_text
    assert "TOP_SECRET_TOKEN" not in log_text
    assert "KEY123" not in har_text
    assert "KEY123" not in log_text


@pytest.mark.parametrize("legend, keys, locs", [
    pytest.param("F3=Exit   F7=PF3", [("PF3", "Exit"), ("PF7", "PF3")], ["key=Exit", "//key[@aid='PF7'][@row='5']"],
                 id="label is another key's AID"),
    pytest.param("F3=Exit   F7=F3", [("PF3", "Exit"), ("PF7", "F3")], ["key=Exit", "//key[@aid='PF7'][@row='5']"],
                 id="label is another key's short name"),
    pytest.param("F1=Exit   F3=EXIT", [("PF1", "Exit"), ("PF3", "EXIT")],
                 ["//key[@aid='PF1'][@row='5']", "//key[@aid='PF3'][@row='5']"], id="labels differ only in case"),
    pytest.param("PF3=MENU ENTER=CONFIRMAR PF12=SALIR", [("PF3", "MENU"), ("ENTER", "CONFIRMAR"), ("PF12", "SALIR")],
                 ["key=MENU", "key=CONFIRMAR", "key=SALIR"], id="ENTER beside a PF key"),
    pytest.param("ENTER=Valider | PF3=Quitter | CLEAR=Annuler", [("ENTER", "Valider"), ("PF3", "Quitter"), ("CLEAR", "Annuler")],
                 ["key=Valider", "key=Quitter", "key=Annuler"], id="entries between bars"),
    pytest.param("PLEASE ENTER: NAME   PF3=Exit", [("PF3", "Exit")], ["key=Exit"], id="ENTER in a prompt"),
    pytest.param("PLEASE RE-ENTER=PASSWORD   PF3=Exit", [("PF3", "Exit")], ["key=Exit"], id="ENTER inside a hyphenated word"),
])
def test_a_pf_key_row_advertises_a_locator_that_resolves_to_that_key(legend: str, keys: list, locs: list) -> None:
    rows, cols = 6, 60
    size = rows * cols
    fa, dc = bytearray(size), bytearray(b"\x40" * size)
    dc[4 * cols : 4 * cols + len(legend)] = legend.encode("cp037")
    zeros = bytes(size)
    screen = Screen3270.from_planes(rows, cols, 0, False, bytes(fa), bytes(dc), zeros, zeros, zeros)
    assert [(k.key, k.label) for k in screen.pf_keys] == keys

    rows_out = [r for r in screen.to_interactive_elements() if r["extra"]["class"] == "PFKey"]
    assert [r["loc"] for r in rows_out] == locs
    for row in rows_out:
        (resolved,) = screen.locate(row["loc"])
        assert (resolved.key, resolved.label) == (row["extra"]["aid"], row["text"])
    # The AID reading still wins for a bare key name, so key=F3 keeps meaning the PF3 key.
    assert [k.key for k in screen.locate("key=F3")] == ["PF3"]


@pytest.mark.parametrize("back_key, refused", [
    ("PF3", False), ("<PF12>", False), ("BACK", True), ("back", True), ("<Back>", True), ("", True),
    ("< >", True), ("-", True), ("@:", True),
])
def test_back_key_must_name_a_terminal_key(back_key: str, refused: bool) -> None:
    from pydantic import ValidationError
    from optics_framework.engines.drivers.tn3270 import Tn3270Capabilities

    if refused:
        with pytest.raises(ValidationError, match="back_key must name a terminal key"):
            Tn3270Capabilities(back_key=back_key)
    else:
        assert Tn3270Capabilities(back_key=back_key).back_key == back_key


def test_a_popup_key_target_is_not_tapped_as_a_same_named_field() -> None:
    xml = (
        '<screen><fields><field id="f1" label="Exit" text="" bounds="[10,20][30,40]"/></fields>'
        '<keys><key aid="PF3" label="Exit" row="5" col="1" bounds="[0,50][10,60]"/></keys>'
        '<lines><line id="line5" row="5" text="F3=Exit"/></lines></screen>'
    )
    screen = Tn3270PopupScreen(xml)
    assert screen.point_of("text=Exit") == (20, 30)
    assert screen.point_of("key=Exit") is None
