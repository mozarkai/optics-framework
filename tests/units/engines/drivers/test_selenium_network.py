"""Set Network in a Selenium session: chromedriver's network conditions in Chrome, a refusal in Firefox."""
import pytest

pytest.importorskip("selenium")

from selenium.common.exceptions import InvalidSessionIdException, WebDriverException  # noqa: E402

from optics_framework.common.config_handler import Config, ConfigHandler  # noqa: E402
from optics_framework.common.error import Code, OpticsError  # noqa: E402
from optics_framework.common.eventSDK import EventSDK  # noqa: E402
from optics_framework.engines.drivers.selenium import SeleniumDriver  # noqa: E402

pytestmark = pytest.mark.white_box

OFFLINE = ("setNetworkConditions", {"network_conditions": {
    "offline": True, "latency": 0, "download_throughput": -1, "upload_throughput": -1}})
ONLINE = ("deleteNetworkConditions", None)


class WebDriver:
    """A WebDriver session that keeps the commands it was sent; ``refusal`` fails every one of them."""

    def __init__(self, browser="chrome", refusal=None):
        self.capabilities = {"browserName": browser}
        self.refusal = refusal
        self.sent = []

    def execute(self, command, params=None):
        self.sent.append((command, params))
        if self.refusal:
            raise self.refusal
        return {"value": None}

    def quit(self):
        pass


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
