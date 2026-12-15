"""Behavioral tests for ``locator_service``, ``Optics.check_locators``, and ``optics live`` locator checks."""

from __future__ import annotations

import subprocess
import sys
from types import SimpleNamespace
from typing import Any

import pytest

from optics_framework.api.keywords import build_keywords
from optics_framework.common import locator_checks, locator_service, utils
from optics_framework.common.config_handler import Config, ConfigHandler
from optics_framework.common.driver_interface import DriverInterface, ScreenChange
from optics_framework.common.elementsource_interface import ElementSourceInterface
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.idle_devices import IdleDevices
from optics_framework.common.instance_fallback import InstanceFallback
from optics_framework.common.models import ApiData, ElementData, ModuleData
from optics_framework.common.session_manager import Session
from optics_framework.common.strategies import StrategyManager
from optics_framework.helper.live import LiveController, parse_locator_command
from optics_framework.optics import Optics, _Target

pytestmark = pytest.mark.white_box


class _ScreenDriver(DriverInterface):
    """Minimal in-memory driver supporting ``scroll`` variation for locator durability checks."""

    NAME = "fake_web"

    def __init__(self, *, allow_scroll: bool = True) -> None:
        self.allow_scroll = allow_scroll
        self.scrolled = False
        self.variations: list[str] = []

    def launch_app(self, app_identifier=None, app_activity=None, event_name=None):
        return None

    def launch_other_app(self, app_name, event_name=None):
        return None

    def get_app_version(self):
        return "1.0"

    def press_element(self, element, repeat=1, event_name=None):
        return None

    def press_coordinates(self, coor_x, coor_y, repeat=1, event_name=None):
        return None

    def press_percentage_coordinates(
        self, percentage_x, percentage_y, repeat=1, event_name=None
    ):
        return None

    def enter_text(self, text, event_name=None):
        return None

    def enter_text_element(self, element, text, event_name=None):
        return None

    def enter_text_using_keyboard(self, text, event_name=None):
        return None

    def press_keycode(self, keycode, event_name=None):
        return None

    def clear_text(self, event_name=None):
        return None

    def clear_text_element(self, element, event_name=None):
        return None

    def swipe(self, x_coor, y_coor, direction, swipe_length, event_name=None):
        return None

    def swipe_percentage(
        self, x_percentage, y_percentage, direction, swipe_percentage, event_name=None
    ):
        return None

    def swipe_element(self, element, direction, swipe_length, event_name=None):
        return None

    def scroll(self, direction, duration=1000, event_name=None):
        return None

    def get_text_element(self, element):
        return ""

    def terminate(self):
        return None

    def force_terminate_app(self, app_name, event_name=None):
        return None

    def execute_script(self, script, *args, event_name=None):
        return None

    def get_driver_session_id(self):
        return "fake-session"

    def vary_screen(self, change: ScreenChange, size: tuple[int, int] | None = None):
        self.variations.append(change.value)
        if change == ScreenChange.SCROLL and self.allow_scroll:
            self.scrolled = True

            def _undo() -> None:
                self.scrolled = False

            return _undo
        raise OpticsError(
            Code.E0105, message=f"Look {change.value!r} is not supported."
        )


class _ScreenSource(ElementSourceInterface):
    """Minimal in-memory element source whose rows shift slightly on scroll."""

    def __init__(self, driver: _ScreenDriver, rows: list[dict[str, Any]]) -> None:
        self._driver = driver
        self._rows = rows

    def _current_rows(self) -> list[dict[str, Any]]:
        shift = 10 if self._driver.scrolled else 0
        out = []
        for row in self._rows:
            x1, y1, x2, y2 = row["bounds"]
            out.append({**row, "bounds": [x1, y1 + shift, x2, y2 + shift]})
        return out

    def _matches(self, locator: str) -> list[dict[str, Any]]:
        rows = self._current_rows()
        clean = locator.strip()
        if clean.startswith("css="):
            expr = clean[4:]
            if expr.startswith("#"):
                want_id = expr[1:]
                return [r for r in rows if (r.get("extra") or {}).get("id") == want_id]
            if expr.startswith('[data-qa="') and expr.endswith('"]'):
                want_qa = expr[len('[data-qa="') : -2]
                return [
                    r for r in rows if (r.get("extra") or {}).get("data-qa") == want_qa
                ]
            return []
        if clean.startswith("xpath="):
            expr = clean[6:]
            return [
                r
                for r in rows
                if r.get("xpath") == expr
                or (
                    '@data-qa="' in expr
                    and (r.get("extra") or {}).get("data-qa") in expr
                )
            ]
        if clean.startswith("//"):
            return [r for r in rows if r.get("xpath") == clean]
        return [r for r in rows if r.get("text") == clean or r.get("label") == clean]

    def capture(self):
        return None

    def get_page_source(self):
        return ("<html></html>", "0")

    def get_interactive_elements(self, filter_config=None, compact=False):
        return self._current_rows()

    def count(self, locator: str) -> int:
        return len(self._matches(locator))

    def locate(self, element: str, index: int = 0):
        hits = self._matches(element)
        if index >= len(hits):
            return None
        return hits[index]

    def get_bbox_for_element(self, element: Any):
        if isinstance(element, dict) and "bounds" in element:
            x1, y1, x2, y2 = element["bounds"]
            return ((float(x1), float(y1)), (float(x2), float(y2)))
        return None

    def assert_elements(self, elements, timeout=30, rule="any"):
        return None


SAMPLE_ROWS: list[dict[str, Any]] = [
    {
        "text": "Pay now",
        "label": "Pay now",
        "cls": "button",
        "bounds": [10, 10, 110, 50],
        "xpath": '//button[@data-qa="pay-btn"]',
        "extra": {"tag": "button", "id": "pay-id", "data-qa": "pay-btn"},
    },
    {
        "text": "Cancel",
        "label": "Cancel",
        "cls": "button",
        "bounds": [130, 10, 230, 50],
        "xpath": '//button[@data-qa="cancel-btn"]',
        "extra": {"tag": "button", "id": "cancel-id", "data-qa": "cancel-btn"},
    },
]


def _make_session(
    rows: list[dict[str, Any]] | None = None,
    *,
    elements: ElementData | None = None,
    driver: _ScreenDriver | None = None,
    driverless: bool = False,
    device: str | None = None,
    idle: IdleDevices | None = None,
) -> Any:
    drv = None if driverless else (driver or _ScreenDriver())
    source = (
        _ScreenSource(drv, rows if rows is not None else SAMPLE_ROWS)
        if drv is not None
        else None
    )
    manager = (
        StrategyManager(
            element_source=InstanceFallback([source]),
            text_detection=InstanceFallback([]),
            image_detection=InstanceFallback([]),
        )
        if source is not None
        else None
    )
    verifier_stub = SimpleNamespace(strategy_manager=manager)

    class _OpticsStub:
        def build(self, cls):
            return verifier_stub

    cfg = Config(save_captures=False, halt_duration=0)
    session = SimpleNamespace(
        session_id="s1",
        device=device,
        driver=drv,
        optics=_OpticsStub(),
        elements=elements if elements is not None else ElementData(),
        modules=ModuleData(),
        apis=ApiData(),
        config=cfg,
        config_handler=ConfigHandler(cfg),
        inline_templates={},
        devices={},
        idle=idle if idle is not None else IdleDevices(),
    )
    session.group = session
    session.on_device = Session.on_device.__get__(session, Session)
    return session


def _make_optics_over(session: Any, *, multi_device: bool = False) -> Optics:
    optics = Optics()
    optics.session_id = session.session_id
    idle = session.group.idle
    kw = build_keywords(session, device=False)
    if multi_device:
        session.device = "PH1"
        session2 = _make_session(SAMPLE_ROWS, device="PH2", idle=idle)
        session2.session_id = "s2"
        session2.group = session
        session.devices = {"PH1": session, "PH2": session2}
        idle.watch({"PH1": [session.driver], "PH2": [session2.driver]})
        optics._targets = {
            "PH1": _Target("PH1", session, kw, idle),
            "PH2": _Target("PH2", session2, kw, idle),
        }
    else:
        optics._targets = {None: _Target(None, session, kw, idle)}
    return optics


def test_locator_service_imports_without_fastapi():
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; import optics_framework.common.locator_service; print('fastapi' in sys.modules)",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert proc.stdout.strip() == "False"


def test_build_request_normalizes_sdk_and_robot_inputs():
    req = locator_service.build_request(
        at="60, 30",
        looks="reread, scroll",
        timeout_s="15",
        secret=True,
    )
    assert req.at == (60.0, 30.0)
    assert req.looks == ["reread", "scroll"]
    assert req.timeout_s == 15.0
    assert req.secret is True


@pytest.mark.parametrize(
    "kwargs",
    [
        {},
        {"at": (10, 20), "locator": "Pay now"},
        {"at": "only-one"},
        {"at": "abc,def"},
        {"locator": "Pay now", "looks": ["not_a_real_look"]},
        {"locator": "Pay now", "timeout_s": 0},
    ],
    ids=[
        "none-picked",
        "two-picked",
        "bad-at-arity",
        "non-numeric-at",
        "unknown-look",
        "zero-timeout",
    ],
)
def test_build_request_rejects_invalid_inputs_with_e0403(kwargs):
    with pytest.raises(OpticsError) as caught:
        locator_service.build_request(**kwargs)
    assert caught.value.code == Code.E0403


def test_check_measures_candidates_by_at_locator_and_saved_element():
    el_data = ElementData()
    el_data.add_element("pay_btn", 'css=[data-qa="pay-btn"]')
    el_data.add_element("pay_btn", "Pay now")
    driver = _ScreenDriver()
    session = _make_session(elements=el_data, driver=driver)

    by_point = locator_service.check(session, locator_service.LocatorCheck(at=(60, 30)))
    by_locator = locator_service.check(
        session, locator_service.LocatorCheck(locator='css=[data-qa="pay-btn"]')
    )
    by_saved = locator_service.check(
        session, locator_service.LocatorCheck(element="pay_btn")
    )

    for report in (by_point, by_locator, by_saved):
        assert report["target"]["label"] == "Pay now"
        assert len(report["looks"]) == 3  # initial + reread + scroll
        best = report["candidates"][report["order"][0]]
        assert best["survived"] == 3
        assert all(r["found"] == "same" and r["count"] == 1 for r in best["results"])

    saved_candidates = [c for c in by_saved["candidates"] if c.get("saved")]
    assert [c["locator"] for c in saved_candidates] == [
        'css=[data-qa="pay-btn"]',
        "Pay now",
    ]
    assert "scroll" in driver.variations


def test_check_errors_on_missing_element_missing_target_and_driverless_session():
    session = _make_session()
    missing_el_req = locator_service.LocatorCheck(element="no_such_el")
    with pytest.raises(OpticsError) as missing_el:
        locator_service.check(session, missing_el_req)
    assert missing_el.value.code == Code.E0403

    missing_target_req = locator_service.LocatorCheck(at=(999, 999))
    with pytest.raises(OpticsError) as missing_target:
        locator_service.check(session, missing_target_req)
    assert missing_target.value.code == Code.E0201

    driverless = _make_session(driverless=True)
    no_driver_req = locator_service.LocatorCheck(locator="Pay now")
    with pytest.raises(OpticsError) as no_driver:
        locator_service.check(driverless, no_driver_req)
    assert no_driver.value.code == Code.E0501


def test_check_redacts_secret_flag_stored_secret_values_and_filters_saved_text():
    pin_rows = [
        {
            "text": "4819",
            "label": "4819",
            "cls": "button",
            "bounds": [10, 10, 110, 50],
            "xpath": '//button[normalize-space(.)="4819"]',
            "loc": 'xpath=//button[normalize-space(.)="4819"]',
            "extra": {"tag": "button", "id": "pin-id", "data-qa": "pin-display"},
        }
    ]
    el_data = ElementData()
    el_data.add_element("pay_btn", 'css=[data-qa="pay-btn"]')
    el_data.add_element(
        "pay_btn", 'xpath=//button[@id="pay-id" and normalize-space(.)="Pay now"]'
    )
    el_data.add_element("pay_btn", 'xpath=//input[@value="4819"]')
    el_data.add_element("pay_btn", 'css=input[value="4819"]')
    el_data.add_element("pay_btn", 'xpath=//input[@value-label="PIN"]')
    el_data.add_element("pay_btn", "Pay now")
    el_data.add_element("pay_btn", "TEXT_ONLY:Pay now")
    el_data.add_element("pay_btn", "pay.png")
    session = _make_session(elements=el_data)

    by_flag = locator_service.check(
        session, locator_service.LocatorCheck(element="pay_btn", secret=True)
    )
    assert by_flag["target"]["label"] == locator_checks.REDACTED
    assert {c["kind"] for c in by_flag["candidates"]}.isdisjoint(
        {"text", "ocr", "image"}
    )
    saved_locators = [c["locator"] for c in by_flag["candidates"] if c.get("saved")]
    assert saved_locators == ['css=[data-qa="pay-btn"]', 'xpath=//input[@value-label="PIN"]']

    pin_elements = ElementData()
    utils.store_result(pin_elements, "secret_pin", "4819")
    pin_session = _make_session(rows=pin_rows, elements=pin_elements)

    by_stored_secret = locator_service.check(
        pin_session, locator_service.LocatorCheck(element="secret_pin")
    )
    by_secret_screen_value = locator_service.check(
        pin_session, locator_service.LocatorCheck(at=(60, 30))
    )

    for report in (by_stored_secret, by_secret_screen_value):
        assert report["target"]["label"] == locator_checks.REDACTED
        assert {c["kind"] for c in report["candidates"]}.isdisjoint(
            {"text", "ocr", "image"}
        )
        assert not any("4819" in c["locator"] for c in report["candidates"])


    password_row = [
        {
            "text": "Password",
            "label": "Password",
            "cls": "input",
            "bounds": [10, 10, 110, 50],
            "xpath": '//input[@id="password"]',
            "extra": {
                "tag": "input",
                "id": "password",
                "type": "password",
                "aria-label": "Password",
                "value-label": "PIN",
            },
        }
    ]
    pw_session = _make_session(rows=password_row)
    pw_report = locator_service.check(
        pw_session, locator_service.LocatorCheck(at=(60, 30))
    )
    pw_locators = {c["locator"] for c in pw_report["candidates"]}
    assert 'xpath=//input[@id="password"]' in pw_locators
    assert 'xpath=//input[@value-label="PIN"]' in pw_locators
    assert pw_report["target"]["label"] == locator_checks.REDACTED


def test_optics_sdk_check_locators_works_single_and_multi_device():
    uninitialized = Optics()
    with pytest.raises(ValueError, match="Setup not complete"):
        uninitialized.check_locators(locator="Pay now")

    session = _make_session()
    optics = _make_optics_over(session)
    report = optics.check_locators(at="60,30", looks="reread,scroll")
    assert report["target"]["label"] == "Pay now"
    assert report["candidates"][report["order"][0]]["survived"] == 3

    multi = _make_optics_over(_make_session(), multi_device=True)
    try:
        with pytest.raises(OpticsError) as ambiguous:
            multi.check_locators(locator="Pay now")
        assert ambiguous.value.code == Code.E0501

        routed = multi.device("PH1").check_locators(locator="Pay now")
        assert routed["target"]["label"] == "Pay now"
    finally:
        multi._targets["PH1"].idle.stop()


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("${pay_btn}", {"element": "pay_btn", "secret": False}),
        (
            "60,30 --looks reread,scroll --secret",
            {"at": "60,30", "looks": "reread,scroll", "secret": True},
        ),
        (
            "Pay now --timeout=12.5",
            {"locator": "Pay now", "timeout_s": 12.5, "secret": False},
        ),
        (
            '"Pay now" --looks reread',
            {"locator": "Pay now", "looks": "reread", "secret": False},
        ),
        (
            'xpath=//button[@data-qa="pay-btn"]',
            {"locator": 'xpath=//button[@data-qa="pay-btn"]', "secret": False},
        ),
        (
            'xpath=//button[@aria-label="Pay  now"]',
            {"locator": 'xpath=//button[@aria-label="Pay  now"]', "secret": False},
        ),
        (
            'xpath=//button[@aria-label="Pay --secret now"]',
            {
                "locator": 'xpath=//button[@aria-label="Pay --secret now"]',
                "secret": False,
            },
        ),
        (
            '"--secret" --looks reread',
            {"locator": "--secret", "looks": "reread", "secret": False},
        ),
        (
            'Pay now --timeout="12.5" --looks="reread,scroll"',
            {
                "locator": "Pay now",
                "timeout_s": 12.5,
                "looks": "reread,scroll",
                "secret": False,
            },
        ),
    ],
    ids=[
        "saved-element",
        "point-with-flags",
        "unquoted-text-timeout",
        "quoted-text-looks",
        "xpath-locator",
        "xpath-double-space",
        "xpath-embedded-flag",
        "quoted-flag-literal",
        "quoted-equals-flags",
    ],
)
def test_parse_locator_command_parses_targets_and_flags(raw, expected):
    assert parse_locator_command(raw) == expected


@pytest.mark.parametrize(
    "raw",
    ["", "--secret", "--looks", "--timeout abc", "--unknown foo", '"unterminated'],
    ids=[
        "empty",
        "flag-only",
        "missing-looks-val",
        "bad-timeout",
        "unknown-flag",
        "bad-quote",
    ],
)
def test_parse_locator_command_rejects_bad_syntax(raw):
    with pytest.raises(OpticsError) as caught:
        parse_locator_command(raw)
    assert caught.value.code == Code.E0403


def test_live_controller_check_locators_and_format_report():
    session = _make_session()
    controller = object.__new__(LiveController)
    controller.session = session
    controller._action_keyword = SimpleNamespace()
    controller.ensure_elements_loaded = lambda: None

    report = controller.check_locators(locator="Pay now", looks="reread,scroll")
    summary = locator_service.format_report(report)
    assert "Target: Pay now (button)" in summary
    assert "[3/3]" in summary
    assert "Pay now" in summary

    empty_summary = locator_service.format_report(
        {"target": {"label": "Box"}, "looks": [], "candidates": []}
    )
    assert "No candidate locators found." in empty_summary

    controller._action_keyword = None
    with pytest.raises(OpticsError) as no_driver:
        controller.check_locators(locator="Pay now")
    assert no_driver.value.code == Code.E0501
