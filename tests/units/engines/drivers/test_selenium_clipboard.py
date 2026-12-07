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
    """A WebDriver session whose clipboard script answers with ``reply`` on a secure page; it keeps what it was asked
    to do and the pages it opened."""

    def __init__(self, browser="chrome", url="https://shop.example/invite", reply=None):
        self.capabilities = {"browserName": browser}
        self.current_url = url
        self.reply = {} if reply is None else reply
        self.granted, self.writes, self.opened, self.quit_called = [], [], [], False
        self.switch_to = self

    def execute(self, command, params):
        self.granted.append((command, params["descriptor"]["name"]))

    def execute_async_script(self, script, write, text):
        if isinstance(self.reply, Exception):
            raise self.reply
        if not self.current_url.startswith("https://"):
            return {"error": "insecure"}
        if write and not self.reply.get("error"):
            self.writes.append(text)
        return self.reply

    def new_window(self, kind):
        self.current_url = "about:blank"

    def set_page_load_timeout(self, seconds):
        pass

    def get(self, url):
        self.opened.append(url)
        self.current_url = url

    def quit(self):
        self.quit_called = True


def session(browser="chrome", url="https://shop.example/invite", reply=None, args=None):
    if args is None:
        args = ("-headless",) if browser == "firefox" else ("--headless=new",)
    caps: dict = {"browserName": browser}
    if browser == "firefox":
        caps["moz:firefoxOptions"] = {"args": list(args)}
    else:
        caps["goog:chromeOptions"] = {"args": list(args)}
    driver = SeleniumDriver({"capabilities": caps}, event_sdk=Events())
    driver.driver = WebDriver(browser, url, reply)
    # Mirror start_session classification so keyword paths match a real launch.
    driver._session_browser = browser
    driver._session_uses_host_clipboard = driver._host_clipboard_from_capabilities(browser, caps)
    return driver


@pytest.mark.parametrize(("browser", "supported"), [("chrome", True), ("firefox", True), ("safari", False)])
def test_a_session_offers_the_clipboard_only_in_a_browser_that_has_it(browser, supported):
    driver = session(browser)

    assert driver.supports("get_clipboard_text") is supported
    assert driver.supports("set_clipboard_text") is supported


def test_firefox_uses_the_clipboard_without_set_permissions():
    """geckodriver cannot grant clipboard permissions; Firefox relies on launch prefs instead."""
    driver = session("firefox", reply={"text": "REF-2026"})

    assert driver.get_clipboard_text() == "REF-2026"
    driver.set_clipboard_text("WELCOME2026")

    assert driver.driver.granted == []
    assert driver.driver.writes == ["WELCOME2026"]


def test_firefox_start_session_keeps_clipboard_prefs_caller_prefs_and_headless_arg(monkeypatch):
    """start_session must serialize prefs and -headless together; set_capability alone drops args."""
    captured: dict = {}

    class Remote:
        def __init__(self, command_executor=None, options=None):
            captured["options"] = options
            self.capabilities = {"browserName": "firefox"}

        def quit(self):
            pass

    monkeypatch.setattr("optics_framework.engines.drivers.selenium.webdriver.Remote", Remote)
    driver = SeleniumDriver(
        {
            "url": "http://localhost:4444/wd/hub",
            "capabilities": {
                "browserName": "firefox",
                "moz:firefoxOptions": {
                    "args": ["-headless"],
                    "prefs": {"toolkit.telemetry.enabled": False},
                },
            },
        },
        event_sdk=Events(),
    )

    driver.start_session()

    serialized = captured["options"].to_capabilities().get("moz:firefoxOptions") or {}
    prefs = serialized.get("prefs") or {}
    assert "-headless" in serialized.get("args", [])
    assert prefs.get("dom.events.testing.asyncClipboard") is True
    assert prefs.get("dom.events.asyncClipboard.readText") is True
    assert prefs.get("toolkit.telemetry.enabled") is False
    assert driver.uses_host_clipboard() is False


def test_uses_host_clipboard_follows_browser_name_override_not_configured_chrome_args():
    driver = SeleniumDriver(
        {
            "capabilities": {
                "browserName": "chrome",
                "goog:chromeOptions": {"args": ["--headless=new"]},
            }
        },
        event_sdk=Events(),
    )
    # Configured Chrome is headless, but start_session(browser_name="firefox") would launch headed Firefox.
    options = driver._get_browser_options("firefox")
    driver._session_browser = "firefox"
    driver._session_uses_host_clipboard = driver._host_clipboard_from_options("firefox", options)

    assert driver.uses_host_clipboard() is True
    assert driver.supports("get_clipboard_text") is False


def test_headed_firefox_refuses_the_clipboard_with_e0105():
    driver = session("firefox", args=())

    assert driver.supports("get_clipboard_text") is False
    with pytest.raises(OpticsError) as refused:
        driver.get_clipboard_text()
    assert refused.value.code == Code.E0105
    assert "headless" in str(refused.value).lower()


def test_a_site_is_granted_the_clipboard_once():
    driver = session(reply={"text": "REF-2026"})

    assert driver.get_clipboard_text() == "REF-2026"
    driver.set_clipboard_text("WELCOME2026")

    assert driver.driver.granted == [("setPermissions", "clipboard-read"), ("setPermissions", "clipboard-write")]
    assert driver.driver.writes == ["WELCOME2026"]


@pytest.mark.parametrize(("url", "reply", "says"), [
    ("http://shop.example/invite", {"error": "insecure"}, "secure page (https or localhost)"),
    ("https://shop.example/invite", {"error": "NotAllowedError: Read permission denied."},
     "Could not read the clipboard: NotAllowedError"),
], ids=["insecure page", "refused"])
def test_a_page_that_cannot_reach_the_clipboard_fails_with_e0401_and_says_why(url, reply, says):
    driver = session(url=url, reply=reply)

    with pytest.raises(OpticsError) as failed:
        driver.get_clipboard_text()

    assert failed.value.code == Code.E0401
    assert says in str(failed.value)


@pytest.mark.parametrize(("used", "reply", "last_url", "args", "cleared", "opened", "warned"), [
    (True, {}, None, ("--headless=new",), [""], [], False),
    (False, {}, None, ("--headless=new",), [], [], False),
    (True, {"error": "NotAllowedError: Write permission denied."}, None, ("--headless=new",), [], [], True),
    (True, {}, "http://plain.example/", (), [""], ["https://shop.example/"], False),
    (True, {}, "http://plain.example/", ("--headless=new",), [], [], True),
    (True, ConnectionResetError("connection lost"), None, ("--headless=new",), [], [], True),
], ids=["used", "untouched", "clear refused", "headed, then an insecure page", "headless, then an insecure page",
        "connection lost"])
def test_ending_a_session_empties_the_clipboard_only_when_it_used_it(
    internal_log, used, reply, last_url, args, cleared, opened, warned
):
    driver = session(reply={"text": "REF-2026"}, args=args)
    webdriver = driver.driver
    if used:
        driver.get_clipboard_text()
    webdriver.reply = reply
    webdriver.current_url = last_url or webdriver.current_url

    driver.terminate()

    assert webdriver.writes == cleared
    assert webdriver.opened == opened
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


@pytest.mark.parametrize(
    ("firefox_options", "host"),
    [
        ({"args": ["-headless"]}, False),
        ({"args": ["--headless"]}, False),
        ({"args": []}, True),
        ("not-a-dict", True),
        ({"args": "not-a-list"}, True),
        (None, True),
    ],
    ids=["-headless", "--headless", "headed", "malformed options", "malformed args", "missing options"],
)
def test_firefox_uses_host_clipboard_matches_headless_args_and_fails_closed(firefox_options, host):
    caps = {"browserName": "firefox"}
    if firefox_options is not None:
        caps["moz:firefoxOptions"] = firefox_options
    driver = SeleniumDriver({"capabilities": caps}, event_sdk=Events())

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
