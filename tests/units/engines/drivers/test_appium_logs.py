"""Get Logs reads the device logs the Appium server captured: logcat on Android, the system and crash logs on iOS."""
from datetime import datetime, timezone

import pytest
from appium import webdriver as appium_webdriver
from selenium.common.exceptions import InvalidSessionIdException, WebDriverException

from optics_framework.common.error import Code, OpticsError
from optics_framework.optics import Optics
from tests.units.fake_appium import AppiumServer, appium_driver

ANDROID = {"platformName": "Android", "appium:automationName": "UiAutomator2", "appium:appPackage": "in.app"}
IOS = {"platformName": "iOS", "appium:automationName": "XCUITest", "appium:bundleId": "in.app"}
MAC = {"platformName": "Mac", "appium:automationName": "Mac2", "appium:bundleId": "in.app"}
ANDROID_WITHOUT_APP = {key: value for key, value in ANDROID.items() if key != "appium:appPackage"}
EPOCH_MS = 1_796_000_000_000


class DeviceLogs:
    """The server's log buffers: like Appium, each getLog hands out the lines that arrived since the last one."""

    def __init__(self, **refusals):
        self.pending: dict[str, list] = {}
        self.refusals = refusals

    def arrive(self, kind, *messages):
        start = len(self.pending.get(kind, ()))
        self.pending.setdefault(kind, []).extend(
            {"timestamp": EPOCH_MS + start + index, "level": "ALL", "message": message}
            for index, message in enumerate(messages)
        )

    def __call__(self, params):
        if params["type"] in self.refusals:
            raise self.refusals[params["type"]]
        return {"value": self.pending.pop(params["type"], [])}


def session(monkeypatch, tmp_path, capabilities, logs, remote=False):
    monkeypatch.setattr(appium_webdriver, "Remote", AppiumServer({"getLog": logs}).remote)
    monkeypatch.setenv("OPTICS_DRIVER_ALLOWED_HOSTS", "appium.test:4723")
    optics = Optics()
    optics.setup(config={
        "driver_sources": [{"appium": {"enabled": True, "url": "http://appium.test:4723", "capabilities": capabilities}}],
        "elements_sources": [{"appium_find_element": {"enabled": True}}],
        "execution_output_path": str(tmp_path),
        "remote_caller": remote,
    })
    optics.launch_app()
    return optics


def test_logcat_lines_by_level_and_since_the_last_call(monkeypatch, tmp_path):
    logs = DeviceLogs()
    optics = session(monkeypatch, tmp_path, ANDROID, logs)
    logs.arrive("logcat",
                "12-03 12:34:56.100  1234  1250 V Choreographer: frame",
                "12-03 12:34:56.200  1234  1250 I ActivityManager: Start proc in.app",
                "12-03 12:34:56.300  1234  1250 W in.app: slow response from /cart",
                "E/PaymentSdk( 1234): card declined")
    first = optics.get_logs(level="all", since_last_call="true")
    logs.arrive("logcat",
                "12-03 12:34:57.000  1234  1234 E AndroidRuntime: FATAL EXCEPTION: main",
                "12-03 12:34:57.001  1234  1234 E AndroidRuntime: Process: in.app, PID: 1234",
                "12-03 12:34:57.002  1234  1234 I in.app: unrelated")
    later = optics.get_logs(level="error", since_last_call="true")
    newest = optics.get_logs(level="warning", contains="fatal")

    assert [(r["source"], r["level"]) for r in first] == [
        ("logcat", "debug"), ("logcat", "info"), ("logcat", "warning"), ("logcat", "error"),
    ]
    assert first[0]["timestamp"] == datetime.fromtimestamp(EPOCH_MS / 1000, timezone.utc).isoformat(timespec="milliseconds")
    assert [r["message"].split(": ", 1)[1] for r in later] == ["FATAL EXCEPTION: main", "Process: in.app, PID: 1234"]
    assert [r["message"] for r in newest] == ["12-03 12:34:57.000  1234  1234 E AndroidRuntime: FATAL EXCEPTION: main"]


def test_logcat_keeps_the_apps_lines_so_other_apps_cannot_push_its_crash_out(monkeypatch, tmp_path):
    logs = DeviceLogs()
    optics = session(monkeypatch, tmp_path, ANDROID, logs)
    logs.arrive("logcat",
                "12-04 10:52:17.000  1859  1900 W GoogleApp: another app's line",
                "12-04 10:52:17.082   580   612 I ActivityManager: Start proc 4321:in.app/u0a190 for activity in.app/.Main",
                "12-04 10:52:17.300  4321  4321 I in.app: home shown")
    started = optics.get_logs(level="all", since_last_call="true")
    logs.arrive("logcat",
                "12-04 10:52:23.639  4321  4321 E AndroidRuntime: FATAL EXCEPTION: main",
                "12-04 10:52:23.639  4321  4321 E AndroidRuntime: Process: in.app, PID: 4321",
                "12-04 10:52:23.657   580   600 I ActivityManager: Process in.app (pid 4321) has died",
                "12-04 10:52:23.660   580   600 I ActivityManager: Process in.app.helper (pid 4400) has died",
                '12-04 10:52:23.700  2001  2020 I appium  : AppiumResponse: {"value":"<hierarchy package=\\"in.app\\">"}',
                "E/appium  ( 2001): page source of in.app",
                *(f"12-04 10:52:24.065  1859  2455 W GoogleApp: at y.run(PG:{n})" for n in range(3000)))
    crash = optics.get_logs(level="info", since_last_call="true")

    assert [r["message"].split(": ", 1)[1] for r in started] == [
        "Start proc 4321:in.app/u0a190 for activity in.app/.Main", "home shown",
    ]
    assert [r["message"].split(": ", 1)[1] for r in crash] == [
        "FATAL EXCEPTION: main", "Process: in.app, PID: 4321", "Process in.app (pid 4321) has died",
    ]


@pytest.mark.parametrize("inspect_first", [None, "false", "true"])
def test_a_crash_report_names_the_apps_process_when_no_start_was_seen(monkeypatch, tmp_path, inspect_first):
    logs = DeviceLogs()
    optics = session(monkeypatch, tmp_path, ANDROID, logs)
    logs.arrive("logcat",
                "12-04 10:52:22.000  1859  2455 W GoogleApp: unrelated",
                "12-04 10:52:23.639  4321  4321 E AndroidRuntime: FATAL EXCEPTION: main")
    if inspect_first is not None:
        assert len(optics.get_logs(level="all", since_last_call=inspect_first)) == 2
        # A quoted start or crash in a server reply must not discard the real crash header.
        logs.arrive("logcat", "I/appium(900): Start proc 999:in.app/u0a190", "I/appium(900): Process: in.app, PID: 999")
        assert any("FATAL EXCEPTION" in r["message"] for r in optics.get_logs(level="all"))
    logs.arrive("logcat",
                "12-04 10:52:23.639  4321  4321 E AndroidRuntime: Process: in.app, PID: 4321",
                "12-04 10:52:23.640  1859  2455 W GoogleApp: unrelated again")
    if inspect_first == "true":
        recent = optics.get_logs(level="all", since_last_call="true")
        assert [r["message"].split(": ", 1)[1] for r in recent] == ["Process: in.app, PID: 4321"]
    assert [r["message"].split(": ", 1)[1] for r in optics.get_logs(level="all")] == [
        "FATAL EXCEPTION: main", "Process: in.app, PID: 4321",
    ]


def test_a_remote_session_gets_only_the_lines_the_apps_processes_write(monkeypatch, tmp_path):
    logs = DeviceLogs()
    optics = session(monkeypatch, tmp_path, ANDROID, logs, remote=True)
    # A line naming the app may come from any app; a line with no process id cannot be traced to its writer.
    named_by_others = ["12-04 10:52:17.000  1859  1900 W GoogleApp: data for in.app: card 4111",
                       "W/GoogleApp: data for in.app: card 4111", "I/appium: page source of in.app"]
    logs.arrive("logcat", *named_by_others, "12-04 10:52:17.100   580   612 I ActivityManager: Displayed in.app/.Main")
    before = optics.get_logs(level="all", since_last_call="true")
    logs.arrive("logcat", "12-04 10:52:18.000  4321  4321 W OldApp: written while another app held the id",
                "12-04 10:52:18.082   580   612 I ActivityManager: Start proc 4321:in.app/u0a190 for activity in.app/.Main",
                "12-04 10:52:18.300  4321  4321 I Home: home shown", *named_by_others,
                '12-04 10:52:18.400  2001  2020 I appium  : AppiumResponse: {"value":"Process in.app (pid 4321) has died"}',
                "12-04 10:52:18.500  4321  4321 I Home: still running",
                "12-04 10:52:19.000   580   600 I ActivityManager: Process in.app (pid 4321) has died",
                "12-04 10:52:20.000  4321  4321 W GoogleApp: another app given the app's old process id")

    after = optics.get_logs(level="all", since_last_call="true")
    logs.arrive("logcat", "12-04 10:52:22.000  4500  4500 I Other: written while another app held the id",
                "12-04 10:52:22.500   580   600 I ActivityManager: Process other.app (pid 4500) has died",
                "12-04 10:52:23.639  4500  4500 E AndroidRuntime: FATAL EXCEPTION: main",
                "12-04 10:52:23.639  4500  4500 E AndroidRuntime: java.lang.IllegalStateException: cart",
                "12-04 10:52:23.639  4500  4500 E AndroidRuntime: Process: in.app, PID: 4500",
                "12-04 10:52:23.700  1859  1900 W GoogleApp: Process: in.app, PID: 2200",
                "12-04 10:52:23.750  1859  1900 W GoogleApp: Start proc 2200:in.app/u0a190 for activity in.app/.Main",
                "12-04 10:52:23.800  2200  2200 I Contacts: another app's line")

    assert before == []
    assert [r["message"].split(": ", 1)[1] for r in after] == ["home shown", "still running"]
    assert [r["message"].split(": ", 1)[1] for r in optics.get_logs(level="all", since_last_call="true")] == [
        "FATAL EXCEPTION: main", "java.lang.IllegalStateException: cart", "Process: in.app, PID: 4500",
    ]


@pytest.mark.parametrize(("capabilities", "kind", "says"), [
    pytest.param(IOS, "syslog", "system and crash logs", id="ios"),
    pytest.param(ANDROID_WITHOUT_APP, "logcat", "appium:appPackage", id="android naming no app"),
])
def test_a_remote_session_is_refused_a_log_of_the_whole_device(monkeypatch, tmp_path, capabilities, kind, says):
    logs = DeviceLogs()
    optics = session(monkeypatch, tmp_path, capabilities, logs, remote=True)
    logs.arrive(kind, "12-04 10:52:17.000  1859  1900 W GoogleApp: another app's line")
    with pytest.raises(OpticsError) as caught:
        optics.get_logs(level="all", since_last_call="true")
    assert caught.value.code == Code.E0501
    assert says in str(caught.value)
    assert logs.pending[kind], "refused before the read, so the server's lines stay unread"


def test_a_new_session_starts_a_new_log(monkeypatch, tmp_path):
    logs = DeviceLogs()
    optics = session(monkeypatch, tmp_path, ANDROID, logs)
    logs.arrive("logcat", "12-04 10:52:17.300  4321  4321 I in.app: first session")
    first = optics.get_logs(level="all")
    optics.close_and_terminate_app()
    optics.launch_app()
    logs.arrive("logcat", "12-04 10:53:17.300  4400  4400 I in.app: second session")

    assert [r["message"].split(": ", 1)[1] for r in first] == ["first session"]
    assert [r["message"].split(": ", 1)[1] for r in optics.get_logs(level="all")] == ["second session"]


def test_ios_syslog_and_crash_reports(monkeypatch, tmp_path):
    logs = DeviceLogs()
    optics = session(monkeypatch, tmp_path, IOS, logs)
    report = "Exception Type:  EXC_CRASH (SIGABRT)\n" + "x" * 30_000
    logs.arrive("syslog",
                "Dec  3 12:34:56 iPhone SpringBoard(FrontBoard)[57] <Notice>: app launched",
                "Dec  3 12:34:57 iPhone in.app[880] <Error>: payment sheet failed",
                "2026-12-03 12:34:58.000 Df in.app[880:1a2b] [in.app:net] request sent",
                "2026-12-03 12:34:58.100 E  in.app[880:1a2b] [in.app:net] request failed")
    logs.arrive("crashlog", report)
    records = optics.get_logs(level="all")

    assert [(r["source"], r["level"]) for r in records] == [
        ("syslog", "info"), ("syslog", "error"), ("syslog", "info"), ("syslog", "error"), ("crashlog", "error"),
    ]
    assert records[-1]["message"] == report[:20_000] + "…"


def test_a_log_type_the_server_refuses_is_skipped_while_another_reads(monkeypatch, tmp_path):
    logs = DeviceLogs(crashlog=WebDriverException("Unsupported log type 'crashlog'"))
    optics = session(monkeypatch, tmp_path, IOS, logs)
    logs.arrive("syslog", "Dec  3 12:34:57 iPhone in.app[880] <Error>: payment sheet failed")
    assert [r["message"] for r in optics.get_logs(level="error")] == [
        "Dec  3 12:34:57 iPhone in.app[880] <Error>: payment sheet failed",
    ]


@pytest.mark.parametrize(("capabilities", "refusals", "code", "says"), [
    pytest.param(ANDROID, {"logcat": WebDriverException("Logcat capture is not started")}, Code.E0105,
                 "appium:skipLogcatCapture", id="logcat capture off"),
    pytest.param(IOS, {kind: WebDriverException("Log capture is not started") for kind in ("syslog", "crashlog")},
                 Code.E0105, "appium:skipLogCapture", id="ios capture off"),
    pytest.param(ANDROID, {"logcat": InvalidSessionIdException("A session is either terminated or not started")},
                 Code.E0106, "session", id="the session ended"),
])
def test_a_server_with_no_readable_log_refuses(monkeypatch, tmp_path, capabilities, refusals, code, says):
    optics = session(monkeypatch, tmp_path, capabilities, DeviceLogs(**refusals))
    with pytest.raises(OpticsError) as caught:
        optics.get_logs()
    assert caught.value.code == code
    assert says in str(caught.value)


@pytest.mark.parametrize(("capabilities", "supported"), [(ANDROID, True), (MAC, False)],
                         ids=["android", "mac"])
def test_only_phones_and_android_tv_offer_get_logs(monkeypatch, capabilities, supported):
    assert appium_driver(monkeypatch, AppiumServer(), capabilities).supports("read_logs") is supported
