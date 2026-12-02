"""The clipboard in a Selenium session: which browsers have it, how a page that refuses it fails, and the clean-up."""
import pytest

pytest.importorskip("selenium")

from selenium.common.exceptions import InvalidSessionIdException  # noqa: E402

from optics_framework.common.error import Code, OpticsError  # noqa: E402
from optics_framework.engines.drivers.selenium import SeleniumDriver  # noqa: E402

pytestmark = pytest.mark.white_box


class Events:
    def capture_event(self, name):
        pass

    def send_all_events(self):
        pass


class WebDriver:
    """A WebDriver session whose clipboard script answers with ``reply``; it keeps what it was asked to do."""

    def __init__(self, browser="chrome", url="https://shop.example/invite", reply=None):
        self.capabilities = {"browserName": browser}
        self.current_url = url
        self.reply = {} if reply is None else reply
        self.granted, self.writes, self.quit_called = [], [], False

    def execute(self, command, params):
        self.granted.append((command, params["descriptor"]["name"]))

    def execute_async_script(self, script, write, text):
        if isinstance(self.reply, Exception):
            raise self.reply
        if write:
            self.writes.append(text)
        return self.reply

    def quit(self):
        self.quit_called = True


def session(browser="chrome", url="https://shop.example/invite", reply=None, args=("--headless=new",)):
    driver = SeleniumDriver(
        {"capabilities": {"browserName": browser, "goog:chromeOptions": {"args": list(args)}}}, event_sdk=Events()
    )
    driver.driver = WebDriver(browser, url, reply)
    return driver


@pytest.mark.parametrize(("browser", "supported"), [("chrome", True), ("firefox", False)])
def test_a_session_offers_the_clipboard_only_in_a_browser_that_has_it(browser, supported):
    driver = session(browser)

    assert driver.supports("get_clipboard_text") is supported
    assert driver.supports("set_clipboard_text") is supported


def test_firefox_refuses_the_clipboard_with_e0105():
    driver = session("firefox")

    with pytest.raises(OpticsError) as refused:
        driver.get_clipboard_text()

    assert refused.value.code == Code.E0105
    assert driver.driver.granted == []


def test_a_site_is_granted_the_clipboard_once():
    driver = session(reply={"text": "REF-2026"})

    assert driver.get_clipboard_text() == "REF-2026"
    driver.set_clipboard_text("WELCOME2026")

    assert driver.driver.granted == [("setPermissions", "clipboard-read"), ("setPermissions", "clipboard-write")]
    assert driver.driver.writes == ["WELCOME2026"]


@pytest.mark.parametrize(("reply", "says"), [
    ({"error": "insecure"}, "secure page (https or localhost)"),
    ({"error": "NotAllowedError: Read permission denied."}, "Could not read the clipboard: NotAllowedError"),
], ids=["insecure page", "refused"])
def test_a_page_that_cannot_reach_the_clipboard_fails_with_e0401_and_says_why(reply, says):
    driver = session(url="http://shop.example/invite", reply=reply)

    with pytest.raises(OpticsError) as failed:
        driver.get_clipboard_text()

    assert failed.value.code == Code.E0401
    assert says in str(failed.value)


@pytest.mark.parametrize(("used", "reply", "cleared", "warned"), [
    (True, {"text": "REF-2026"}, [""], False),
    (False, {"text": "REF-2026"}, [], False),
    (True, {"error": "insecure"}, [""], True),
    (True, ConnectionResetError("connection lost"), [], True),
], ids=["used", "untouched", "clear refused", "connection lost"])
def test_ending_a_session_empties_the_clipboard_only_when_it_used_it(internal_log, used, reply, cleared, warned):
    driver = session(reply={"text": "REF-2026"})
    webdriver = driver.driver
    if used:
        driver.get_clipboard_text()
    webdriver.reply = reply

    driver.terminate()

    assert webdriver.writes == cleared
    assert webdriver.quit_called is True
    assert any("may still hold" in text for _, text in internal_log) is warned


@pytest.mark.parametrize(("args", "host"), [(("--headless=new",), False), ((), True)], ids=["headless", "headed"])
def test_only_a_headed_browser_uses_its_machine_clipboard(args, host):
    assert session(args=args).uses_host_clipboard() is host


@pytest.mark.parametrize(
    ("chrome_options", "host"),
    [
        ({"args": ["--headless"]}, False),
        ({"args": ["--headless=new"]}, False),
        ({"args": ["--headless=old"]}, False),
        ({"args": ["--headless-fake"]}, True),
        ({"args": ["--headless=false"]}, True),
        ({"args": ["--headless=new"], "debuggerAddress": "127.0.0.1:9222"}, True),
        ("not-a-dict", True),
        ({"args": "not-a-list"}, True),
    ],
    ids=[
        "headless",
        "headless=new",
        "headless=old",
        "bogus headless-fake",
        "bogus headless=false",
        "debuggerAddress",
        "malformed chromeOptions",
        "malformed args",
    ],
)
def test_uses_host_clipboard_matches_real_headless_flags_and_fails_closed(chrome_options, host):
    driver = SeleniumDriver(
        {"capabilities": {"browserName": "chrome", "goog:chromeOptions": chrome_options}},
        event_sdk=Events(),
    )

    assert driver.uses_host_clipboard() is host


def test_a_dead_selenium_session_surfaces_as_e0106_from_clipboard():
    driver = session(reply=InvalidSessionIdException("A session is either terminated or not started"))

    with pytest.raises(OpticsError) as failed:
        driver.get_clipboard_text()

    assert failed.value.code == Code.E0106


def test_an_insecure_page_failure_does_not_wipe_the_clipboard_on_terminate(internal_log):
    driver = session(url="about:blank", reply={"error": "insecure"})
    webdriver = driver.driver

    with pytest.raises(OpticsError):
        driver.get_clipboard_text()

    driver.terminate()

    assert webdriver.writes == []
    assert webdriver.quit_called is True
    assert not any("may still hold" in text for _, text in internal_log)
