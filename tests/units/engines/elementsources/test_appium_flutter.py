import base64
import json
from types import SimpleNamespace

import pytest

pytest.importorskip("appium")

from selenium.common.exceptions import WebDriverException  # noqa: E402

from optics_framework.common import utils  # noqa: E402
from optics_framework.common.elementsource_interface import ScreenPoint  # noqa: E402
from optics_framework.common.error import Code, OpticsError  # noqa: E402
from optics_framework.engines.drivers.appium import Appium  # noqa: E402
from optics_framework.engines.elementsources.appium_flutter import (  # noqa: E402
    AppiumFlutter,
    parse_flutter_locator,
    parse_render_tree,
    serialize_flutter_finder,
)

pytestmark = pytest.mark.white_box


class _FakeSwitchTo:
    def __init__(self, driver):
        self._driver = driver

    def context(self, name: str) -> None:
        self._driver.context_switches.append(name)
        self._driver.current_context = name


class _FakeFlutterWebDriver:
    def __init__(
        self,
        *,
        contexts: list[str] | None = None,
        capabilities: dict | None = None,
        centers: dict[str, tuple[float, float]] | None = None,
        texts: dict[str, str] | None = None,
        bounds: dict[str, tuple[tuple[float, float], tuple[float, float]]] | None = None,
        window_size: dict[str, int] | None = None,
        render_tree: str = "",
        integration_elements: dict[tuple[str, str], list[object]] | None = None,
    ):
        self.contexts = list(contexts) if contexts is not None else ["NATIVE_APP", "FLUTTER"]
        self.current_context = "NATIVE_APP"
        self.capabilities = capabilities or {"platformName": "Android"}
        self.context_switches: list[str] = []
        self._centers = centers or {}
        self._texts = texts or {}
        self._bounds = bounds or {}
        self._window_size = window_size or {"width": 400, "height": 800}
        self._render_tree = render_tree
        self._integration_elements = integration_elements or {}
        self.switch_to = _FakeSwitchTo(self)

    def get_window_size(self) -> dict[str, int]:
        return dict(self._window_size)

    def execute_script(self, script: str, *args):
        if script == "flutter:getRenderTree":
            return self._render_tree
        finder = args[0] if args else ""
        if script == "flutter:waitFor":
            if finder not in self._centers and finder not in self._bounds:
                raise WebDriverException(f"Widget not found: {finder}")
            return True
        if script == "flutter:getCenter":
            if finder not in self._centers:
                raise WebDriverException(f"Widget not found: {finder}")
            dx, dy = self._centers[finder]
            return {"dx": dx, "dy": dy}
        if script == "flutter:getOffset":
            offset_type = (args[1] or {}).get("offsetType") if len(args) > 1 and isinstance(args[1], dict) else None
            tl, br = self._bounds[finder]
            dx, dy = tl if offset_type == "topLeft" else br
            return {"dx": dx, "dy": dy}
        if script == "flutter:getText":
            return self._texts.get(finder)
        raise WebDriverException(f"Unsupported script: {script}")

    def find_elements(self, by: str, value: str) -> list[object]:
        return list(self._integration_elements.get((by, value), []))


def _appium_with_fake(fake_wd: _FakeFlutterWebDriver, platform: str = "Android") -> Appium:
    event_sdk = SimpleNamespace(
        get_current_time_for_events=lambda: "0",
        capture_event_with_time_input=lambda *args: None,
        capture_event=lambda *args: None,
        send_all_events=lambda: None,
    )
    app = Appium(
        config={"capabilities": {"platformName": platform, "deviceName": "emulator"}},
        event_sdk=event_sdk,
    )
    app.driver = fake_wd
    return app


@pytest.mark.parametrize(
    ("locator", "expected_type", "expected_parsed"),
    [
        ("key=login_btn", "Flutter", ("key", "login_btn")),
        ("flutter:key=submit_btn", "Flutter", ("key", "submit_btn")),
        ("semantics=Sign in button", "Flutter", ("semantics", "Sign in button")),
        ("tooltip=Help", "Flutter", ("tooltip", "Help")),
        ("type=ElevatedButton", "Flutter", ("type", "ElevatedButton")),
        ("type=Settings", "Flutter", ("type", "Settings")),
        ("key=logo.png", "Flutter", ("key", "logo.png")),
        ("flutter:text=Continue", "Flutter", ("text", "Continue")),
        ("text=Login", "Text", ("text", "Login")),
        ("//android.widget.Button", "XPath", None),
        ("css=#btn", "CSS", None),
        ("login.png", "Image", None),
    ],
)
def test_flutter_locator_classification_and_parsing(locator, expected_type, expected_parsed):
    assert utils.determine_element_type(locator) == expected_type
    assert parse_flutter_locator(locator) == expected_parsed


def test_serialize_flutter_finder_payload():
    encoded = serialize_flutter_finder("key", "login_btn")
    decoded = json.loads(base64.b64decode(encoded).decode("utf-8"))
    assert decoded == {
        "finderType": "ByValueKey",
        "keyValueString": "login_btn",
        "keyValueType": "String",
    }


@pytest.mark.parametrize("platform", ["Android", "iOS"])
def test_appium_flutter_locate_switches_context_and_restores_native(platform):
    finder = serialize_flutter_finder("key", "login_btn")
    fake_wd = _FakeFlutterWebDriver(
        capabilities={"platformName": platform},
        centers={finder: (120.4, 340.6)},
        texts={finder: "Sign In"},
    )
    appium = _appium_with_fake(fake_wd, platform=platform)
    source = AppiumFlutter(driver=appium)

    located = source.locate("key=login_btn")

    assert isinstance(located, ScreenPoint)
    assert located == (120, 341)
    assert located.text == "Sign In"
    assert fake_wd.context_switches == ["FLUTTER", "NATIVE_APP"]
    assert fake_wd.current_context == "NATIVE_APP"


def test_appium_flutter_raises_clear_error_when_flutter_context_missing():
    fake_wd = _FakeFlutterWebDriver(contexts=["NATIVE_APP"])
    appium = _appium_with_fake(fake_wd)
    source = AppiumFlutter(driver=appium)

    assert source.can_locate("Login") is False
    assert source.can_locate("key=login_btn") is True
    assert source.get_interactive_elements() == []

    with pytest.raises(OpticsError) as exc:
        source.locate("key=login_btn")
    assert exc.value.code == Code.E0201
    assert "Flutter context is not available" in exc.value.message


def test_appium_flutter_integration_indexing():
    first = SimpleNamespace(rect={"x": 10, "y": 20, "width": 40, "height": 20}, text="First")
    second = SimpleNamespace(rect={"x": 10, "y": 80, "width": 40, "height": 20}, text="Second")
    fake_wd = _FakeFlutterWebDriver(
        contexts=["NATIVE_APP"],
        capabilities={"platformName": "Android", "automationName": "FlutterIntegration"},
        integration_elements={("-flutter type", "ElevatedButton"): [first, second]},
    )
    appium = _appium_with_fake(fake_wd)
    source = AppiumFlutter(driver=appium)

    located = source.locate("type=ElevatedButton", index=1)
    assert located == (30, 90)
    assert located.text == "Second"

    with pytest.raises(OpticsError) as exc:
        source.locate("type=ElevatedButton", index=2)
    assert exc.value.code == Code.E0201


def test_appium_flutter_assertions_and_render_tree():
    finder = serialize_flutter_finder("semantics", "Submit")
    render_tree = (
        "RenderParagraph#a1b2c\n"
        "  offset: Offset(10.0, 20.0)\n"
        "  size: Size(100.0, 40.0)\n"
        '  text: "Color #fff"\n'
    )
    fake_wd = _FakeFlutterWebDriver(centers={finder: (60, 40)}, render_tree=render_tree)
    appium = _appium_with_fake(fake_wd)
    source = AppiumFlutter(driver=appium)

    assert source.check_elements(["semantics=Submit", "key=missing"]) == [True, False]
    ok, _ = source.assert_elements(["semantics=Submit", "key=missing"], rule="any")
    assert ok is True
    with pytest.raises(TimeoutError):
        source.assert_elements(["semantics=Submit", "key=missing"], rule="all")

    elements = source.get_interactive_elements()
    assert elements == [{"class": "RenderParagraph", "actions": ["tap"], "text": "Color #fff", "bounds": "[10,20][110,60]"}]
    assert parse_render_tree("") == []


def test_appium_flutter_visibility_checks_bounds_and_viewport():
    visible_finder = serialize_flutter_finder("key", "shown")
    hidden_finder = serialize_flutter_finder("key", "zero_size")
    offscreen_finder = serialize_flutter_finder("key", "offscreen")
    fake_wd = _FakeFlutterWebDriver(
        bounds={
            visible_finder: ((10.0, 20.0), (110.0, 60.0)),
            hidden_finder: ((10.0, 20.0), (10.0, 20.0)),
            offscreen_finder: ((10.0, 900.0), (110.0, 950.0)),
        },
        window_size={"width": 400, "height": 800},
    )
    appium = _appium_with_fake(fake_wd)
    source = AppiumFlutter(driver=appium)

    assert source.check_elements(["key=shown", "key=zero_size", "key=offscreen"], visible=False) == [True, True, True]
    assert source.check_elements(["key=shown", "key=zero_size", "key=offscreen"], visible=True) == [True, False, False]
    ok, _ = source.assert_elements_visible(["key=shown"], rule="all")
    assert ok is True
    with pytest.raises(TimeoutError):
        source.assert_elements_visible(["key=offscreen"], rule="all")
