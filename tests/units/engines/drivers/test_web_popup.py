"""WebPopupScreen and browser driver popup_screen integration."""
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from pydantic import ValidationError
from selenium.common.exceptions import WebDriverException

from optics_framework.common.config_handler import Config, ConfigHandler
from optics_framework.common.eventSDK import EventSDK
from optics_framework.common.models import PopupDetect
from optics_framework.common.popup_guard import PopupGuard, PopupIO, PopupRun, Verdict
from optics_framework.engines.drivers.playwright import Playwright
from optics_framework.engines.drivers.selenium import SeleniumDriver
from optics_framework.engines.drivers.web_popup import WebPopupScreen, app_id_from_url
from tests.units.popup_helpers import rule

pytestmark = pytest.mark.white_box

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)

PLAIN_HTML = """<!doctype html>
<html>
<head><title>Store</title><style>.x{display:none}</style></head>
<body>
  <main><h1>Balance</h1><button id="transfer-btn">Transfer</button></main>
  <script>var secret = "ignore script text";</script>
  <div hidden>Hidden banner</div>
  <div aria-hidden="true">Screen-reader hidden</div>
</body>
</html>"""

COOKIE_DIALOG_HTML = """<!doctype html>
<html>
<body>
  <main><button id="buy-now">Buy Now</button></main>
  <div id="cookie-banner" role="dialog" aria-modal="true">
    <p>We use cookies</p>
    <button id="accept-cookies">Accept all</button>
  </div>
</body>
</html>"""

NATIVE_DIALOG_OPEN = '<html><body><dialog open><p>Session expiring</p><button>Continue</button></dialog></body></html>'
NATIVE_DIALOG_CLOSED = '<html><body><dialog><p>Closed modal</p></dialog><p>Dashboard</p></body></html>'
ALERT_DIALOG_HTML = '<html><body><div role="alertdialog"><p>Confirm delete</p></div></body></html>'


class TestReadableAndMeta:
    @pytest.mark.parametrize(("source", "readable", "platform"), [
        pytest.param(PLAIN_HTML, True, "web", id="valid HTML"),
        pytest.param("", False, None, id="empty string"),
        pytest.param("   ", False, None, id="whitespace only"),
        pytest.param(None, False, None, id="None"),
    ])
    def test_readable_and_platform(self, source, readable, platform):
        screen = WebPopupScreen(source, app_id="shop.example.com")
        assert screen.readable is readable
        assert screen.platform == platform
        assert screen.alerts_outside_source is False

    @pytest.mark.parametrize(("url", "expected"), [
        pytest.param("https://shop.example.com:8443/checkout?token=secret", "shop.example.com:8443", id="https with port and query"),
        pytest.param("http://localhost:3000/login", "localhost:3000", id="localhost"),
        pytest.param("file:///tmp/index.html", None, id="file URL"),
        pytest.param(None, None, id="None URL"),
    ])
    def test_app_id_from_url(self, url, expected):
        assert app_id_from_url(url) == expected


class TestVisibilityAndDialog:
    def test_hidden_and_non_content_tags_excluded_from_text(self):
        screen = WebPopupScreen(PLAIN_HTML)
        text = screen.text
        assert "Balance" in text
        assert "Transfer" in text
        assert "ignore script text" not in text
        assert "Hidden banner" not in text
        assert "Screen-reader hidden" not in text
        assert ".x{display:none}" not in text

    @pytest.mark.parametrize(("source", "expected"), [
        pytest.param(PLAIN_HTML, (False, "in_app", "Balance Transfer", "Balance"), id="plain page"),
        pytest.param(COOKIE_DIALOG_HTML, (True, "in_app", "We use cookies Accept all", "We use cookies"), id="role=dialog"),
        pytest.param(NATIVE_DIALOG_OPEN, (True, "in_app", "Session expiring Continue", "Session expiring"), id="open <dialog>"),
        pytest.param(NATIVE_DIALOG_CLOSED, (False, "in_app", "Dashboard", "Dashboard"), id="closed <dialog>"),
        pytest.param(ALERT_DIALOG_HTML, (True, "in_app", "Confirm delete", "Confirm delete"), id="role=alertdialog"),
        pytest.param(None, (False, "in_app", "", ""), id="unreadable"),
    ])
    def test_dialog_metadata(self, source, expected):
        screen = WebPopupScreen(source)
        assert (screen.has_dialog(), screen.kind(), screen.popup_text(), screen.popup_title()) == expected

    def test_point_of_always_returns_none_for_locate_path(self):
        assert WebPopupScreen(COOKIE_DIALOG_HTML).point_of("css=#accept-cookies") is None


class TestMatches:
    @pytest.mark.parametrize(("kwargs", "expected", "missed"), [
        pytest.param({"text_contains": ["cookies"]}, ["text_contains"], "", id="text_contains hit"),
        pytest.param({"text_contains": ["missing"]}, None, "text_contains", id="text_contains miss"),
        pytest.param({"resource_id": "cookie-banner"}, ["resource_id"], "", id="resource_id hit"),
        pytest.param({"resource_id": "#cookie-banner"}, ["resource_id"], "", id="resource_id with hash"),
        pytest.param({"resource_id": "no-such-id"}, None, "resource_id", id="resource_id miss"),
        pytest.param({"xpath": "//div[@role='dialog']//button[@id='accept-cookies']"}, ["xpath"], "", id="xpath hit"),
        pytest.param({"xpath": "//div[@id='missing']"}, None, "xpath", id="xpath miss"),
        pytest.param({"css": "#cookie-banner[role='dialog']"}, ["css"], "", id="css hit"),
        pytest.param({"css": "#missing.modal"}, None, "css", id="css miss"),
        pytest.param(
            {"text_contains": ["cookies"], "resource_id": "cookie-banner", "css": "div[aria-modal='true']"},
            ["text_contains", "resource_id", "css"],
            "",
            id="combined keys all match",
        ),
        pytest.param(
            {"text_contains": ["cookies"], "css": "#wrong-id"},
            None,
            "css",
            id="combined keys partial miss",
        ),
    ])
    def test_matches(self, kwargs, expected, missed):
        screen = WebPopupScreen(COOKIE_DIALOG_HTML)
        assert screen.matches(PopupDetect(**kwargs)) == expected
        assert screen.missed == missed

    def test_css_skips_hidden_element(self):
        assert WebPopupScreen(PLAIN_HTML).matches(PopupDetect(css="div[hidden]")) is None

    def test_unreadable_screen_matches_nothing(self):
        assert WebPopupScreen(None).matches(PopupDetect(css="#cookie-banner")) is None

    def test_invalid_css_rejected_at_model_validation(self):
        with pytest.raises(ValidationError):
            PopupDetect(css="div[unclosed")


class TestPopupGuardWithWebScreen:
    def test_guard_handles_dom_popup_via_locate_tap(self):
        state = {"html": COOKIE_DIALOG_HTML}
        taps = []

        def tap(target):
            taps.append(target)
            if target == "css=#accept-cookies":
                state["html"] = PLAIN_HTML
                return True
            return False

        cookie_rule = rule(
            "Cookies",
            detect={"css": "#cookie-banner[role='dialog']", "text_contains": ["We use cookies"]},
            action={"type": "tap", "target": "css=#accept-cookies"},
        )
        run = PopupRun(id="web1")
        io = PopupIO(
            read_source=lambda: state["html"],
            screen_of=lambda raw: WebPopupScreen(raw, app_id="shop.example.com"),
            tap=tap,
            tap_at=lambda _x, _y: None,
            back=lambda: None,
            alert=lambda _b: None,
            run_module=lambda _m: None,
            read_alert=lambda: None,
            screenshot=lambda: None,
            save_image=lambda _i, _n: None,
            save_text=lambda _t, _n: None,
        )
        guard = PopupGuard(lambda: [cookie_rule], io, lambda: run, sleep=lambda _s: None, now=lambda: NOW)
        guard.begin_step("press_element", "Buy Now")

        outcome = guard.on_failure()

        assert outcome.verdict is Verdict.HANDLED
        assert taps == ["css=#accept-cookies"]
        assert run.count("Cookies", Verdict.HANDLED) == 1
        assert run.events[-1]["platform"] == "web"
        assert run.events[-1]["app_id"] == "shop.example.com"


class TestDriverPopupScreenHook:
    def test_playwright_popup_screen_uses_page_url(self):
        driver = Playwright({"enabled": True, "capabilities": {"headless": True}}, EventSDK(ConfigHandler(Config())))
        driver.page = SimpleNamespace(url="https://app.example.com/cart?item=1")
        screen = driver.popup_screen(COOKIE_DIALOG_HTML)
        assert isinstance(screen, WebPopupScreen)
        assert screen.app_id == "app.example.com"
        assert screen.platform == "web"

    def test_selenium_popup_screen_handles_url_and_webdriver_errors(self):
        driver = SeleniumDriver(
            {"enabled": True, "url": "http://localhost:4444/wd/hub", "capabilities": {"browserName": "chrome"}},
            EventSDK(ConfigHandler(Config())),
        )
        driver.driver = SimpleNamespace(current_url="https://shop.example.org/home")
        screen = driver.popup_screen(COOKIE_DIALOG_HTML)
        assert isinstance(screen, WebPopupScreen)
        assert screen.app_id == "shop.example.org"

        class _BrokenDriver:
            @property
            def current_url(self):
                raise WebDriverException("session closed")

        driver.driver = _BrokenDriver()
        fallback_screen = driver.popup_screen(PLAIN_HTML)
        assert isinstance(fallback_screen, WebPopupScreen)
        assert fallback_screen.app_id is None
