"""Set Network in a Selenium session: chromedriver's network conditions in Chrome, a refusal in Firefox."""
import pytest

pytest.importorskip("selenium")

from selenium.common.exceptions import InvalidSessionIdException, NoSuchWindowException, WebDriverException  # noqa: E402

from optics_framework.common.config_handler import Config, ConfigHandler  # noqa: E402
from optics_framework.common.error import Code, OpticsError  # noqa: E402
from optics_framework.common.eventSDK import EventSDK  # noqa: E402
from optics_framework.engines.drivers.selenium import SeleniumDriver  # noqa: E402

pytestmark = pytest.mark.white_box

OFFLINE = ("setNetworkConditions", {"network_conditions": {
    "offline": True, "latency": 0, "download_throughput": -1, "upload_throughput": -1}})
ONLINE = ("deleteNetworkConditions", None)


class WebDriver:
    """A WebDriver session that keeps the commands it was sent; ``refusal`` fails every one of them.

    Like chromedriver, it sets network conditions on the tab in use, and on each tab it switches to while they are
    set; deleting them clears the tab in use only. ``offline`` holds the tabs whose network is cut, and a tab in
    ``closed`` is still listed but is gone by the time the session switches to it. ``refusals`` fails the commands
    it names. The clipboard script works on a tab that is online and fails on one that is offline."""

    def __init__(self, browser="chrome", refusal=None, tabs=("first",), refusals=None):
        self.capabilities = {"browserName": browser}
        self.refusal, self.refusals = refusal, dict(refusals or {})
        self.sent = []
        self.current_url, self.clipboard, self.quit_called = "https://shop.example/checkout", "", False
        self.tabs, self.tab, self.closed = list(tabs), tabs[0], set()
        self.offline, self.conditions = set(), False
        self.switch_to = self

    @property
    def window_handles(self):
        return list(self.tabs)

    @property
    def current_window_handle(self):
        if self.tab in self.closed:
            raise NoSuchWindowException(self.tab)
        return self.tab

    def window(self, handle):
        if handle in self.closed:
            raise NoSuchWindowException(handle)
        self.tab = handle
        if self.conditions:
            self.offline.add(handle)

    def execute(self, command, params=None):
        self.sent.append((command, params))
        if self.refusal or command in self.refusals:
            raise self.refusal or self.refusals[command]
        if self.tab in self.closed:
            raise NoSuchWindowException(self.tab)
        if command == "setNetworkConditions":
            self.conditions = True
            self.offline.add(self.tab)
        elif command == "deleteNetworkConditions":
            self.conditions = False
            self.offline.discard(self.tab)
        return {"value": None}

    def execute_async_script(self, script, write, text):
        self.sent.append(("clipboard", text))
        if self.tab in self.offline:
            return {"error": "the network is offline"}
        if write:
            self.clipboard = text
        return {}

    def quit(self):
        self.quit_called = True


def session(monkeypatch, *browsers):
    sessions = iter(browsers)
    monkeypatch.setattr("optics_framework.engines.drivers.selenium.webdriver.Remote", lambda **_: next(sessions))
    driver = SeleniumDriver({"capabilities": {"browserName": browsers[0].capabilities["browserName"]}},
                            event_sdk=EventSDK(ConfigHandler(Config())))
    driver.start_session()
    return driver


@pytest.mark.parametrize(("states", "sent"), [
    (["offline", "online"], [OFFLINE, ONLINE]),
    (["online"], []),
    (["offline", "offline", "online", "online"], [OFFLINE, OFFLINE, ONLINE]),
], ids=["offline then online", "online first", "repeated"])
def test_chrome_goes_offline_through_network_conditions_and_back_by_deleting_them(monkeypatch, states, sent):
    chrome = WebDriver()
    driver = session(monkeypatch, chrome)

    for state in states:
        driver.set_network(state)

    assert chrome.sent == sent


def test_a_new_browser_session_starts_online(monkeypatch):
    first, second = WebDriver(), WebDriver()
    driver = session(monkeypatch, first, second)
    driver.set_network("offline")
    driver.terminate()
    driver.start_session()

    driver.set_network("online")

    assert second.sent == []


@pytest.mark.parametrize(("browser", "supported"), [("chrome", True), ("firefox", False)])
def test_only_chrome_offers_set_network(monkeypatch, browser, supported):
    driver = session(monkeypatch, WebDriver(browser))

    assert driver.supports("set_network") is supported


def test_firefox_refuses_set_network_with_e0105_and_sends_nothing(monkeypatch):
    firefox = WebDriver("firefox")
    driver = session(monkeypatch, firefox)

    with pytest.raises(OpticsError) as refused:
        driver.set_network("offline")

    assert refused.value.code == Code.E0105
    assert firefox.sent == []


@pytest.mark.parametrize(("refusal", "code"), [
    (WebDriverException("unknown command: chromium/network_conditions"), Code.E0401),
    (InvalidSessionIdException("invalid session id"), Code.E0106),
], ids=["server without network conditions", "session gone"])
def test_a_refused_change_says_why(monkeypatch, refusal, code):
    driver = session(monkeypatch, WebDriver(refusal=refusal))

    with pytest.raises(OpticsError) as failed:
        driver.set_network("offline")

    assert failed.value.code == code


def test_online_brings_back_every_tab_the_session_took_offline_and_stays_on_the_tab_in_use(monkeypatch):
    chrome = WebDriver(tabs=("orders", "payment", "help"))
    driver = session(monkeypatch, chrome)
    driver.set_network("offline")
    chrome.switch_to.window("payment")

    driver.set_network("online")

    assert chrome.offline == set()
    assert chrome.tab == "payment"


def test_online_skips_a_tab_closed_since_it_went_offline(monkeypatch):
    chrome = WebDriver(tabs=("orders", "payment", "help"))
    driver = session(monkeypatch, chrome)
    driver.set_network("offline")
    chrome.switch_to.window("help")
    chrome.switch_to.window("orders")
    chrome.closed.add("payment")

    driver.set_network("online")

    assert chrome.offline - chrome.closed == set()
    assert chrome.tab == "orders"


@pytest.mark.parametrize("tab_in_use", ["checkout", "help"])
def test_ending_an_offline_session_brings_chrome_back_online_before_it_empties_the_clipboard(monkeypatch, tab_in_use):
    chrome = WebDriver(tabs=("checkout", "help"))
    driver = session(monkeypatch, chrome)
    driver.set_clipboard_text("4111 1111 1111 1111")
    driver.set_network("offline")
    chrome.switch_to.window(tab_in_use)

    driver.terminate()

    assert chrome.clipboard == ""
    assert chrome.offline == set()
    assert chrome.quit_called


def test_a_session_chrome_cannot_bring_back_online_still_empties_the_clipboard_and_quits(monkeypatch):
    chrome = WebDriver(refusals={"deleteNetworkConditions": WebDriverException("chrome not reachable")})
    driver = session(monkeypatch, chrome)
    driver.set_clipboard_text("4111 1111 1111 1111")
    driver.set_network("offline")

    driver.terminate()

    assert chrome.sent[-2:] == [("deleteNetworkConditions", None), ("clipboard", "")]
    assert chrome.quit_called
    assert driver.driver is None
