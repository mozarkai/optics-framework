"""AppiumFindElement finds elements through the Appium session's own lookups, on a fake Appium server."""
from appium.webdriver.common.appiumby import AppiumBy
from lxml import etree
import pytest

from types import SimpleNamespace

from optics_framework.api.verifier import Verifier
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.instance_fallback import InstanceFallback
from optics_framework.common.strategies import StrategyManager
from optics_framework.engines.elementsources.appium_find_element import AppiumFindElement
from tests.units.fake_appium import AppiumServer, Element, appium_driver

ANDROID = {"platformName": "Android", "appium:automationName": "UiAutomator2", "appium:appPackage": "in.app"}
IOS = {"platformName": "iOS", "appium:automationName": "XCUITest", "appium:bundleId": "in.app"}


class _NativeQueryServer(AppiumServer):
    """Fake Appium server recording ``find_element`` / ``find_elements`` queries and answering native lookups."""

    def __init__(self, page: str = "<hierarchy/>"):
        super().__init__(page=page)
        self.queries: list[tuple[str, str]] = []

    def nodes(self, by, value):
        self.queries.append((by, value))
        if by in (
            AppiumBy.ANDROID_UIAUTOMATOR,
            getattr(AppiumBy, "ANDROID_PREDICATE", "-android predicate string"),
            getattr(AppiumBy, "ANDROID_CLASS_CHAIN", "-android class chain"),
            AppiumBy.IOS_PREDICATE,
            AppiumBy.IOS_CLASS_CHAIN,
        ):
            root = etree.fromstring(self.page.encode()).getroottree()
            return [Element(self, node) for node in root.xpath("//*[@match='1']")]
        return super().nodes(by, value)


def native_source_on(monkeypatch, caps, *nodes):
    server = _NativeQueryServer("<hierarchy>" + "".join(nodes) + "</hierarchy>")
    driver = appium_driver(monkeypatch, server, caps)
    driver.start_session()
    return AppiumFindElement(driver), server


def source_on(monkeypatch, *nodes):
    page = "<hierarchy>" + "".join(nodes) + "</hierarchy>"
    driver = appium_driver(monkeypatch, AppiumServer(page=page), ANDROID)
    driver.start_session()
    return AppiumFindElement(driver)


def button(name, bounds="[0,0][100,50]", displayed="true"):
    return f'<b class="android.widget.Button" name="{name}" bounds="{bounds}" displayed="{displayed}"/>'


@pytest.mark.parametrize(("node", "visible"), [
    pytest.param(button("Option 1"), True, id="on the screen"),
    pytest.param(button("Option 1", bounds="[0,5000][100,5050]"), False, id="scrolled off the screen"),
    pytest.param(button("Option 1", displayed="false"), False, id="hidden"),
    pytest.param(button("Option 2"), False, id="not in the tree"),
])
def test_a_visibility_check(monkeypatch, node, visible):
    assert source_on(monkeypatch, node).check_elements(["Option 1"], visible=True) == [visible]


def test_a_visible_element_passes_the_visibility_assertion(monkeypatch):
    result, timestamp = source_on(monkeypatch, button("Option 1")).assert_elements_visible(["Option 1"], timeout=1)
    assert (result, bool(timestamp)) == (True, True)


def test_an_index_picks_that_match_of_a_text(monkeypatch):
    source = source_on(monkeypatch, button("NEXT"), button("NEXT", bounds="[0,60][100,110]"))
    assert source.locate("NEXT", index=1).rect == {"x": 0, "y": 60, "width": 100, "height": 50}


def test_an_index_past_the_last_match_is_not_found(monkeypatch):
    source = source_on(monkeypatch, button("A"), button("B"))
    with pytest.raises(OpticsError) as caught:
        source.locate("android.widget.Button", index=5)
    assert caught.value.code == Code.E0201


@pytest.mark.parametrize(
    ("caps", "locator", "expected_by", "expected_value"),
    [
        pytest.param(
            ANDROID,
            'uiautomator=new UiSelector().text("Continue")',
            AppiumBy.ANDROID_UIAUTOMATOR,
            'new UiSelector().text("Continue")',
            id="android uiautomator",
        ),
        pytest.param(
            ANDROID,
            "predicate=label == 'Continue' AND visible == 1",
            getattr(AppiumBy, "ANDROID_PREDICATE", "-android predicate string"),
            "label == 'Continue' AND visible == 1",
            id="android predicate",
        ),
        pytest.param(
            ANDROID,
            "classchain=**/XCUIElementTypeButton[`label == 'Continue'`]",
            getattr(AppiumBy, "ANDROID_CLASS_CHAIN", "-android class chain"),
            "**/XCUIElementTypeButton[`label == 'Continue'`]",
            id="android classchain",
        ),
        pytest.param(
            IOS,
            "predicate=label == 'Continue' AND visible == 1",
            AppiumBy.IOS_PREDICATE,
            "label == 'Continue' AND visible == 1",
            id="ios predicate",
        ),
        pytest.param(
            IOS,
            "classchain=**/XCUIElementTypeButton[`label == 'Continue'`]",
            AppiumBy.IOS_CLASS_CHAIN,
            "**/XCUIElementTypeButton[`label == 'Continue'`]",
            id="ios classchain",
        ),
        pytest.param(
            ANDROID,
            "accessibility_id=Continue",
            AppiumBy.ACCESSIBILITY_ID,
            "Continue",
            id="android accessibility_id",
        ),
        pytest.param(
            IOS,
            "accessibility_id=Continue",
            AppiumBy.ACCESSIBILITY_ID,
            "Continue",
            id="ios accessibility_id",
        ),
    ],
)
def test_platform_native_locators_dispatch_to_expected_appium_by(
    monkeypatch, caps, locator, expected_by, expected_value
):
    node = '<b class="btn" name="Continue" match="1" bounds="[0,0][100,50]"/>'
    source, server = native_source_on(monkeypatch, caps, node)
    located = source.locate(locator)
    assert located.rect == {"x": 0, "y": 0, "width": 100, "height": 50}
    assert server.queries == [(expected_by, expected_value)]


def test_platform_native_locator_supports_index(monkeypatch):
    nodes = [
        '<b class="btn" name="Row" match="1" bounds="[0,0][100,40]"/>',
        '<b class="btn" name="Row" match="1" bounds="[0,50][100,90]"/>',
    ]
    source, _ = native_source_on(monkeypatch, ANDROID, *nodes)
    assert source.locate('uiautomator=new UiSelector().text("Row")', index=1).rect == {
        "x": 0,
        "y": 50,
        "width": 100,
        "height": 40,
    }


def test_wrong_platform_locator_is_rejected(monkeypatch):
    foreign_locator = 'uiautomator=new UiSelector().text("OK")'
    source, server = native_source_on(monkeypatch, IOS, button("OK"))
    manager = StrategyManager(element_source=source, text_detection=None, image_detection=None)

    assert source.can_locate(foreign_locator) is False
    matches = manager.locate(foreign_locator)
    with pytest.raises(OpticsError) as caught:
        next(matches)
    assert caught.value.code == Code.E0201

    with pytest.raises(OpticsError) as locate_caught:
        source.locate(foreign_locator)
    assert locate_caught.value.code == Code.E0201
    assert "uiautomator=" in str(locate_caught.value)

    with pytest.raises(OpticsError) as count_caught:
        source.count(foreign_locator)
    assert count_caught.value.code == Code.E0201
    assert "uiautomator=" in str(count_caught.value)
    assert server.queries == []


def test_empty_platform_selector_raises_invalid_input(monkeypatch):
    source, _ = native_source_on(monkeypatch, ANDROID)
    with pytest.raises(OpticsError) as caught:
        source.locate("uiautomator=   ")
    assert caught.value.code == Code.E0205


def test_verifier_assert_presence_with_uiautomator(monkeypatch):
    node = '<b class="btn" name="Save" match="1" bounds="[0,0][100,50]"/>'
    source, server = native_source_on(monkeypatch, ANDROID, node)
    builder = SimpleNamespace(
        get_driver=lambda: InstanceFallback([source.driver]),
        get_element_source=lambda: InstanceFallback([source]),
        get_image_detection=lambda: None,
        get_text_detection=lambda: None,
        session_config=SimpleNamespace(save_captures=False, capture_dir=None),
        event_sdk=SimpleNamespace(capture_event=lambda *a, **kw: None),
        session=None,
    )
    verifier = Verifier(builder)

    assert verifier.assert_presence('uiautomator=new UiSelector().text("Save")', timeout_str="1") is True
    assert server.queries == [(AppiumBy.ANDROID_UIAUTOMATOR, 'new UiSelector().text("Save")')]


def test_raw_webdriver_derives_platform_from_capabilities_and_preserves_wrapper_none():
    class _RawWebDriver:
        def __init__(self, caps):
            self.capabilities = caps
            self.node = type("_Node", (), {"rect": {"x": 0, "y": 0, "width": 10, "height": 10}})()
            self.calls = []

        def find_element(self, by, value):
            self.calls.append((by, value))
            return self.node

        def find_elements(self, by, value):
            self.calls.append((by, value))
            return [self.node]

    raw_android = _RawWebDriver({"platformName": "Android"})
    android_source = AppiumFindElement(raw_android)
    assert android_source.can_locate('uiautomator=new UiSelector().text("Go")') is True
    assert android_source.locate('uiautomator=new UiSelector().text("Go")') is raw_android.node
    assert android_source.count('uiautomator=new UiSelector().text("Go")') == 1

    raw_ios = _RawWebDriver({"appium:platformName": "iOS"})
    ios_source = AppiumFindElement(raw_ios)
    assert ios_source.can_locate('uiautomator=new UiSelector().text("Go")') is False
    with pytest.raises(OpticsError) as caught:
        ios_source.locate('uiautomator=new UiSelector().text("Go")')
    assert caught.value.code == Code.E0201

    wrapper_none = type(
        "_NonNativeWrapper",
        (),
        {"driver": raw_android, "native_ui_platform": lambda self: None},
    )()
    wrapper_source = AppiumFindElement(wrapper_none)
    assert wrapper_source.can_locate('uiautomator=new UiSelector().text("Go")') is False
    with pytest.raises(OpticsError) as wrapper_caught:
        wrapper_source.count('uiautomator=new UiSelector().text("Go")')
    assert wrapper_caught.value.code == Code.E0201
