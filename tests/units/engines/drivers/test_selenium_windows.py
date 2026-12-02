from types import SimpleNamespace

import pytest

pytest.importorskip("selenium")

from selenium.common.exceptions import NoSuchWindowException  # noqa: E402
from selenium.webdriver.remote.webelement import WebElement  # noqa: E402

from optics_framework.engines.drivers import selenium_locator  # noqa: E402
from optics_framework.engines.drivers.selenium import SeleniumDriver  # noqa: E402

pytestmark = pytest.mark.white_box


class _FakeSwitchTo:
    def __init__(self, webdriver):
        self._webdriver = webdriver

    def window(self, handle: str) -> None:
        if handle not in self._webdriver.window_handles:
            raise NoSuchWindowException(handle)
        self._webdriver._current = handle


class _FakeWebDriver:
    def __init__(self, tabs: dict[str, tuple[str, dict[str, object]]]):
        self._tabs = tabs
        self._current = next(iter(tabs))
        self.switch_to = _FakeSwitchTo(self)

    @property
    def window_handles(self) -> list[str]:
        return list(self._tabs)

    @property
    def current_window_handle(self) -> str:
        if self._current not in self._tabs:
            raise NoSuchWindowException(self._current)
        return self._current

    @property
    def title(self) -> str:
        return self._tabs[self.current_window_handle][0]

    def find_elements(self, by: str, value: str) -> list[object]:
        _, elements = self._tabs[self.current_window_handle]
        match = elements.get(value)
        return [match] if match is not None else []


def _selenium_driver(tabs: dict[str, tuple[str, dict[str, object]]]) -> tuple[SeleniumDriver, _FakeWebDriver]:
    fake_wd = _FakeWebDriver(tabs)
    event_sdk = SimpleNamespace(
        get_current_time_for_events=lambda: "0",
        capture_event_with_time_input=lambda *args: None,
        capture_event=lambda *args: None,
        send_all_events=lambda: None,
    )
    driver = SeleniumDriver(
        config={"capabilities": {"browserName": "chrome", "browserURL": "https://example.com"}},
        event_sdk=event_sdk,
    )
    driver.driver = fake_wd
    driver._known_handles = list(fake_wd.window_handles)
    return driver, fake_wd


def test_selenium_respects_explicit_switch_window():
    tabs: dict[str, tuple[str, dict[str, object]]] = {
        "tab-1": ("Home", {}),
        "tab-2": ("Checkout", {}),
    }
    driver, fake_wd = _selenium_driver(tabs)
    fake_wd.switch_to.window("tab-2")

    driver.switch_window("Home")
    driver.require_webdriver()

    assert fake_wd.current_window_handle == "tab-1"


def test_press_element_keeps_located_context_when_delayed_popup_opens():
    tabs: dict[str, tuple[str, dict[str, object]]] = {"tab-1": ("Home", {})}
    driver, fake_wd = _selenium_driver(tabs)
    tabs["tab-2"] = ("Delayed Popup", {})
    seen_handles: list[str] = []

    class _Button:
        def click(self) -> None:
            seen_handles.append(fake_wd.current_window_handle)

    driver.press_element(_Button())

    assert seen_handles == ["tab-1"]
    assert fake_wd.current_window_handle == "tab-2"


def test_execute_script_keeps_element_arg_context_when_delayed_popup_opens():
    tabs: dict[str, tuple[str, dict[str, object]]] = {"tab-1": ("Home", {})}
    driver, fake_wd = _selenium_driver(tabs)
    tabs["tab-2"] = ("Delayed Popup", {})
    seen_handles: list[str] = []
    element_arg = WebElement(fake_wd, "el-1")

    def _execute_script(script: str, *args: object) -> str:
        seen_handles.append(fake_wd.current_window_handle)
        return "ok"

    fake_wd.execute_script = _execute_script

    assert driver.execute_script("return arguments[0];", element_arg) == "ok"
    assert seen_handles == ["tab-1"]
    assert fake_wd.current_window_handle == "tab-2"


def test_execute_script_recovers_with_scalar_args_when_active_tab_closes():
    tabs: dict[str, tuple[str, dict[str, object]]] = {
        "tab-1": ("Home", {}),
        "tab-2": ("Popup", {}),
    }
    driver, fake_wd = _selenium_driver(tabs)
    fake_wd.switch_to.window("tab-2")
    del tabs["tab-2"]
    seen_handles: list[str] = []

    def _execute_script(script: str, *args: object) -> int:
        seen_handles.append(fake_wd.current_window_handle)
        return int(args[0]) + 1

    fake_wd.execute_script = _execute_script

    assert driver.execute_script("return arguments[0] + 1;", 1) == 2
    assert seen_handles == ["tab-1"]
    assert fake_wd.current_window_handle == "tab-1"


def test_press_percentage_coordinates_keeps_measurement_and_click_in_same_window():
    tabs: dict[str, tuple[str, dict[str, object]]] = {"tab-1": ("Home", {})}
    driver, fake_wd = _selenium_driver(tabs)
    seen: list[tuple[str, str]] = []

    def _get_window_size() -> dict[str, int]:
        tabs["tab-2"] = ("Delayed Popup", {})
        return {"width": 1200, "height": 800}

    def _execute_script(script: str, *args: object) -> None:
        seen.append((fake_wd.current_window_handle, script))

    fake_wd.get_window_size = _get_window_size
    fake_wd.execute_script = _execute_script

    driver.press_percentage_coordinates(80, 50)

    assert len(seen) == 1
    assert seen[0][0] == "tab-1"
    assert "960, 400" in seen[0][1]
    assert fake_wd.current_window_handle == "tab-2"


def test_press_coordinates_keeps_located_context_when_delayed_popup_opens():
    tabs: dict[str, tuple[str, dict[str, object]]] = {"tab-1": ("Home", {})}
    driver, fake_wd = _selenium_driver(tabs)
    tabs["tab-2"] = ("Delayed Popup", {})
    seen_handles: list[str] = []

    def _execute_script(script: str, *args: object) -> None:
        seen_handles.append(fake_wd.current_window_handle)

    fake_wd.execute_script = _execute_script

    driver.press_coordinates(100, 200)

    assert seen_handles == ["tab-1"]
    assert fake_wd.current_window_handle == "tab-2"


def test_selenium_recovers_when_new_popup_closes_before_switch():
    home_btn = object()
    tabs: dict[str, tuple[str, dict[str, object]]] = {"tab-1": ("Home", {"#home": home_btn})}
    driver, fake_wd = _selenium_driver(tabs)
    tabs["tab-2"] = ("Popup", {})

    original_window = fake_wd.switch_to.window

    def _window_with_closing_popup(handle: str) -> None:
        if handle == "tab-2":
            tabs.pop("tab-2", None)
        original_window(handle)

    fake_wd.switch_to.window = _window_with_closing_popup

    assert selenium_locator.find(driver, "css=#home") is home_btn
    assert fake_wd.current_window_handle == "tab-1"
    assert driver._known_handles == ["tab-1"]


def test_selenium_recovers_when_fallback_tab_closes_before_switch():
    tabs: dict[str, tuple[str, dict[str, object]]] = {
        "tab-1": ("Home", {}),
        "tab-2": ("Second", {}),
        "tab-3": ("Active", {}),
    }
    driver, fake_wd = _selenium_driver(tabs)
    fake_wd.switch_to.window("tab-3")
    del tabs["tab-3"]

    original_window = fake_wd.switch_to.window

    def _window_with_closing_fallback(handle: str) -> None:
        if handle == "tab-2":
            tabs.pop("tab-2", None)
        original_window(handle)

    fake_wd.switch_to.window = _window_with_closing_fallback

    driver.require_webdriver()

    assert fake_wd.current_window_handle == "tab-1"
    assert driver._known_handles == ["tab-1"]
