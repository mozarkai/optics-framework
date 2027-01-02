import json
import threading
from types import SimpleNamespace

import pytest
from selenium.common import InvalidSessionIdException
from selenium.webdriver.common.bidi.browsing_context import BrowsingContext
from selenium.webdriver.common.bidi.script import Script
from selenium.webdriver.remote.command import Command
from selenium.webdriver.remote.websocket_connection import WebSocketConnection

from optics_framework.common.caller_policy import refuse_unscoped_logs
from optics_framework.common.config_handler import Config, ConfigHandler
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.eventSDK import EventSDK
from optics_framework.common.logging_config import use_secrets
from optics_framework.common.session_logs import select_logs
from optics_framework.engines.drivers import selenium_logs
from optics_framework.engines.drivers.selenium import SeleniumDriver


@pytest.mark.parametrize(("configured", "running", "bidi_logs", "supported"), [
    ("chrome", None, False, True),
    ("firefox", None, False, False),
    ("firefox", "chrome", False, True),
    ("chrome", "firefox", False, False),
    ("firefox", None, True, True),
    ("firefox", "firefox", True, False),
], ids=["chrome before start", "firefox before start", "started as chrome", "started as firefox",
        "firefox with bidi_logs", "firefox whose server opened no BiDi connection"])
def test_browser_logs_are_offered_for_the_browser_the_session_runs(configured, running, bidi_logs, supported):
    driver = SeleniumDriver({"capabilities": {"browserName": configured, "bidi_logs": bidi_logs}},
                            event_sdk=EventSDK(ConfigHandler(Config())))
    if running:
        # start_session(browser_name=...) overrides the configured browser.
        driver.driver = SimpleNamespace(capabilities={"browserName": running})

    assert driver.supports("read_logs") is supported


def _chrome_with(options):
    return SeleniumDriver({"capabilities": {"browserName": "chrome", "goog:chromeOptions": options}},
                          event_sdk=EventSDK(ConfigHandler(Config())))


def test_a_remote_caller_reads_the_log_of_its_own_chrome_but_not_of_one_it_attached_to():
    remote = Config(remote_caller=True)
    attached = _chrome_with({"debuggerAddress": "127.0.0.1:9222"})

    assert refuse_unscoped_logs(remote, _chrome_with({"args": ["--headless=new"]})) is True
    with pytest.raises(OpticsError) as caught:
        refuse_unscoped_logs(remote, attached)
    assert caught.value.code == Code.E0501
    assert "debuggerAddress" in str(caught.value)


class _Browser:
    """A chromedriver session whose browser log hands out each line once."""

    def __init__(self, *messages):
        self.pending = [{"level": "WARNING", "source": "console-api", "message": m, "timestamp": 1_796_000_000_000}
                        for m in messages]
        self.capabilities = {"browserName": "chrome"}

    def execute(self, command, params):
        lines, self.pending = self.pending, []
        return {"value": lines}

    def quit(self):
        pass


def _chrome(monkeypatch, *browsers):
    sessions = iter(browsers)
    monkeypatch.setattr("optics_framework.engines.drivers.selenium.webdriver.Remote", lambda **_: next(sessions))
    return SeleniumDriver({"capabilities": {"browserName": "chrome"}}, event_sdk=EventSDK(ConfigHandler(Config())))


def test_a_secret_in_a_console_message_is_masked_as_json_wrote_it_or_as_typed(monkeypatch):
    browser = _Browser(
        'http://app.test/app.js 12:5 "submitted" "pa\\"ss"',
        'http://app.test/app.js 13:5 "submitted" "pa\\"ss" undefined',
        'http://app.test/app.js 14:5 "failed" Error: bad "cart" id\n    at http://app.test/app.js:14:13',
        'http://app.test/app.js 15:5 "one string with pa\\"ss"',
        'http://app.test/app.js 16:5 "count" 3',
    )
    browser.pending.append({"level": "SEVERE", "source": "javascript", "timestamp": 1_796_000_000_000,
                            "message": 'http://app.test/app.js 17:5 Uncaught Error: bad "cart" id'})
    driver = _chrome(monkeypatch, browser)
    driver.start_session()
    captured = driver.read_logs()
    # The secrets register after their lines arrived, as a store_as secret does when it is read later.
    use_secrets({'pa"ss', 'bad "cart" id'})
    try:
        shown = [r["message"] for r in select_logs(captured, "all", None, 10, False)]
    finally:
        use_secrets(set())

    assert shown == [
        '"submitted" "****"', '"submitted" "****" undefined',
        '"failed" Error: ****\n    at http://app.test/app.js:14:13', "one string with ****", '"count" 3',
        "Uncaught Error: ****",
    ]


def test_a_new_browser_session_starts_a_new_log(monkeypatch):
    driver = _chrome(monkeypatch, _Browser('http://app.test/a.js 1:1 "first session"'),
                     _Browser('http://app.test/a.js 1:1 "second session"'))
    driver.start_session()
    first = driver.read_logs(since_last_call=True)
    driver.terminate()
    driver.start_session()

    assert [r["message"] for r in first] == ["first session"]
    assert [r["message"] for r in driver.read_logs()] == ["second session"]


class _BidiBrowser:
    """A Firefox session whose BiDi connection hands each console entry to its handler on a thread of its own, so the
    entries reach Optics in any order; here, newest first, when the browser answers the next BiDi command."""

    def __init__(self, *entries):
        self.capabilities = {"browserName": "firefox", "webSocketUrl": "ws://127.0.0.1:9222/session/1"}
        self.handlers = {}
        self.unsent = list(entries)
        self.script = SimpleNamespace(
            add_console_message_handler=lambda handler: self._add("console", handler),
            add_javascript_error_handler=lambda handler: self._add("javascript", handler),
            remove_console_message_handler=self.handlers.pop,
            remove_javascript_error_handler=self.handlers.pop,
        )
        self.browsing_context = SimpleNamespace(get_tree=self._deliver)

    def _add(self, kind, handler):
        self.handlers[kind] = handler
        return kind

    def _deliver(self, max_depth=None):
        for entry in reversed(self.unsent):
            self.handlers[entry["type"]](entry)
        self.unsent = []

    def quit(self):
        pass


def test_bidi_logs_reads_the_console_in_the_browsers_order_and_unsubscribes_with_the_session(monkeypatch):
    browser = _BidiBrowser(
        {"type": "console", "level": "info", "text": "page ready", "timestamp": 1_796_000_000_001},
        {"type": "console", "level": "warn", "text": "cart is almost full", "timestamp": 1_796_000_000_002},
        {"type": "javascript", "level": "error", "text": "Error: late failure", "timestamp": 1_796_000_000_003,
         "stackTrace": {"callFrames": [{"url": "http://app.test/app.js", "functionName": "pay", "lineNumber": 13,
                                        "columnNumber": 4}]}},
    )
    started = {}

    def remote(**kwargs):
        started.update(kwargs["options"].to_capabilities())
        return browser

    monkeypatch.setattr("optics_framework.engines.drivers.selenium.webdriver.Remote", remote)
    driver = SeleniumDriver({"capabilities": {"browserName": "firefox", "bidi_logs": True}},
                            event_sdk=EventSDK(ConfigHandler(Config())))
    driver.start_session()
    read = driver.read_logs(since_last_call=True)
    again = driver.read_logs(since_last_call=True)
    driver.terminate()

    assert (started.get("webSocketUrl"), "bidi_logs" in started) == (True, False)
    assert [(r["level"], r["source"], r["message"]) for r in read] == [
        ("info", "console", "page ready"),
        ("warning", "console", "cart is almost full"),
        ("error", "pageerror", "Error: late failure\n    at pay (http://app.test/app.js:14:5)"),
    ]
    assert again == []
    assert browser.handlers == {}


def _bidi_entry(text, at):
    return {"type": "console", "level": "info", "text": text, "timestamp": 1_796_000_000_000 + at, "source": {"realm": "r"}}


class _SocketBrowser:
    """A browser behind Selenium's own BiDi connection, of which only the socket is replaced: it answers each command,
    and sends the entries it logged before its reply, as a browser does."""

    def __init__(self, monkeypatch, name="firefox", browser_log=()):
        monkeypatch.setattr(WebSocketConnection, "_start_ws", lambda connection: setattr(connection, "_started", True))
        self.capabilities = {"browserName": name, "webSocketUrl": "ws://127.0.0.1:9222/session/1"}
        self.unsent, self.browser_log, self.closed, self.ended = [], browser_log, False, False
        self.connection = WebSocketConnection("ws://127.0.0.1:9222/session/1", 1, 0.001)
        self.connection._ws = self
        self.script, self.browsing_context = Script(self.connection, self), BrowsingContext(self.connection)

    def send(self, data):
        if self.closed:
            raise ConnectionError("Connection is already closed.")
        command = json.loads(data)
        if command["method"] == "browsingContext.getTree":
            entries, self.unsent = self.unsent, []
            for entry in entries:
                self.connection._process_message(json.dumps({"method": "log.entryAdded", "params": entry}))
        self.connection._process_message(json.dumps({"id": command["id"], "result": {"contexts": [], "subscription": "1"}}))

    def execute(self, command, params):
        if self.ended:
            raise InvalidSessionIdException("invalid session id")
        if command != Command.GET_LOG:
            return {"value": None}
        lines, self.browser_log = self.browser_log, []
        return {"value": lines}

    def quit(self):
        pass


def _bidi_session(monkeypatch, *browsers):
    sessions = iter(browsers)
    monkeypatch.setattr("optics_framework.engines.drivers.selenium.webdriver.Remote", lambda **_: next(sessions))
    driver = SeleniumDriver({"capabilities": {"browserName": browsers[0].capabilities["browserName"], "bidi_logs": True}},
                            event_sdk=EventSDK(ConfigHandler(Config())))
    driver.start_session()
    return driver


def _new_lines(driver):
    return [r["message"] for r in driver.read_logs(since_last_call=True)]


def test_a_bidi_read_waits_for_an_entry_whose_callback_is_still_running(monkeypatch):
    browser = _SocketBrowser(monkeypatch)
    driver = _bidi_session(monkeypatch, browser)
    resume, read = threading.Event(), []
    field = selenium_logs._field

    def first_held(entry, *names):
        if entry.text == "first":
            assert resume.wait(5)
        return field(entry, *names)

    monkeypatch.setattr(selenium_logs, "_field", first_held)
    browser.unsent = [_bidi_entry("first", 1), _bidi_entry("second", 2)]
    reader = threading.Thread(target=lambda: read.extend(_new_lines(driver)))
    reader.start()
    reader.join(0.3)
    returned_early = not reader.is_alive()
    resume.set()
    reader.join(5)

    assert (returned_early, read) == (False, ["first", "second"])


def test_an_entry_of_an_ended_session_stays_out_of_the_next_sessions_log(monkeypatch):
    ended, following = _SocketBrowser(monkeypatch), _SocketBrowser(monkeypatch)
    driver = _bidi_session(monkeypatch, ended, following)
    running, resume = threading.Event(), threading.Event()
    field = selenium_logs._field

    # Held at its first step, before it has reached the buffer it stores the entry in.
    def held(entry, *names):
        if entry.text == "ended":
            running.set()
            assert resume.wait(5)
        return field(entry, *names)

    monkeypatch.setattr(selenium_logs, "_field", held)
    late = threading.Thread(target=next(iter(ended.connection.callbacks["log.entryAdded"])), args=(_bidi_entry("ended", 1),))
    late.start()
    assert running.wait(5)
    driver.terminate()
    driver.start_session()
    resume.set()
    late.join(5)
    following.unsent = [_bidi_entry("following", 2)]

    assert _new_lines(driver) == ["following"]


def _browser_log_line(text, at):
    return {"level": "WARNING", "source": "console-api", "message": f'http://app.test/app.js 12:5 "{text}"',
            "timestamp": 1_796_000_000_000 + at}


def test_chrome_reads_its_browser_log_once_the_bidi_connection_fails(monkeypatch):
    browser = _SocketBrowser(monkeypatch, "chrome", [
        _browser_log_line("first", 1), _browser_log_line("last read", 2), _browser_log_line("same millisecond", 2)])
    driver = _bidi_session(monkeypatch, browser)
    browser.unsent = [_bidi_entry("first", 1), _bidi_entry("last read", 2)]
    before = _new_lines(driver)
    browser.closed = True
    after = _new_lines(driver)
    browser.browser_log = [_browser_log_line("later", 3)]

    # A line of the last read comes back rather than one of its millisecond being lost.
    assert (before, after, _new_lines(driver)) == (["first", "last read"], ["last read", "same millisecond"], ["later"])


@pytest.mark.parametrize("name", ["firefox", "MicrosoftEdge"])
def test_another_browser_refuses_get_logs_once_the_bidi_connection_fails(monkeypatch, name):
    browser = _SocketBrowser(monkeypatch, name, [_browser_log_line("from the server's log endpoint", 1)])
    driver = _bidi_session(monkeypatch, browser)
    browser.closed = True

    with pytest.raises(OpticsError) as caught:
        driver.read_logs()

    assert caught.value.code == Code.E0105
    assert "Connection is already closed" in str(caught.value)
    assert driver.supports("read_logs") is False


def test_a_session_that_ended_with_its_bidi_connection_is_reported_as_ended(monkeypatch):
    browser = _SocketBrowser(monkeypatch)
    driver = _bidi_session(monkeypatch, browser)
    browser.closed = browser.ended = True

    with pytest.raises(OpticsError) as caught:
        driver.read_logs()

    assert caught.value.code == Code.E0106
