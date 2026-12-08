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
TIZEN = {"platformName": "TizenTV", "appium:appPackage": "in.tv.app"}
WEBOS = {"platformName": "LGTV", "appium:appId": "in.tv.app"}
MAC = {"platformName": "Mac", "appium:automationName": "Xa11y", "appium:app": "com.apple.TextEdit"}
MAC2 = {"platformName": "Mac", "appium:automationName": "Mac2", "appium:app": "com.apple.TextEdit"}
WINDOWS = {"platformName": "Windows", "appium:automationName": "Xa11y", "appium:app": "notepad.exe"}
LINUX = {"platformName": "Linux", "appium:automationName": "Xa11y", "appium:app": "gedit"}
EPOCH_MS = 1_796_000_000_000


class DeviceLogs:
    """The server's log buffers: like Appium, each getLog hands out the lines that arrived since the last one."""

    def __init__(self, **refusals):
        self.pending: dict[str, list] = {}
        self.refusals = refusals

    def arrive(self, kind, *messages, level="ALL"):
        start = len(self.pending.get(kind, ()))
        self.pending.setdefault(kind, []).extend(
            {"timestamp": EPOCH_MS + start + index, "level": level, "message": message}
            for index, message in enumerate(messages)
        )

    def __call__(self, params):
        if params["type"] in self.refusals:
            raise self.refusals[params["type"]]
        return {"value": self.pending.pop(params["type"], [])}


def session(monkeypatch, tmp_path, capabilities, logs, log_types=None, **extra_config):
    handlers = {"getLog": logs}
    if log_types is not None:
        handlers["log_types"] = list(log_types)
    monkeypatch.setattr(appium_webdriver, "Remote", AppiumServer(handlers).remote)
    optics = Optics()
    optics.setup(config={
        "driver_sources": [{"appium": {"enabled": True, "url": "http://appium.test:4723", "capabilities": capabilities}}],
        "elements_sources": [{"appium_find_element": {"enabled": True}}],
        "execution_output_path": str(tmp_path),
        **extra_config,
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


def test_a_crash_report_names_the_apps_process_when_no_start_was_seen(monkeypatch, tmp_path):
    logs = DeviceLogs()
    optics = session(monkeypatch, tmp_path, ANDROID, logs)
    logs.arrive("logcat",
                "12-04 10:52:22.000  1859  2455 W GoogleApp: unrelated",
                "12-04 10:52:23.639  4321  4321 E AndroidRuntime: FATAL EXCEPTION: main",
                "12-04 10:52:23.639  4321  4321 E AndroidRuntime: Process: in.app, PID: 4321",
                "12-04 10:52:23.640  1859  2455 W GoogleApp: unrelated again")
    assert [r["message"].split(": ", 1)[1] for r in optics.get_logs(level="all")] == [
        "FATAL EXCEPTION: main", "Process: in.app, PID: 4321",
    ]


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
    pytest.param(TIZEN, {"browser": WebDriverException("Unsupported log type 'browser'")}, Code.E0105,
                 "keeps no device log", id="tizen browser log unsupported"),
    pytest.param(WEBOS, {"browser": WebDriverException("Unsupported log type 'browser'")}, Code.E0105,
                 "keeps no device log", id="webos browser log unsupported"),
    pytest.param(MAC2, {"syslog": WebDriverException("Unsupported log type 'syslog'")}, Code.E0105,
                 "keeps no device log", id="desktop log unsupported"),
    pytest.param(ANDROID, {"logcat": InvalidSessionIdException("A session is either terminated or not started")},
                 Code.E0106, "session", id="the session ended"),
])
def test_a_server_with_no_readable_log_refuses(monkeypatch, tmp_path, capabilities, refusals, code, says):
    optics = session(monkeypatch, tmp_path, capabilities, DeviceLogs(**refusals))
    with pytest.raises(OpticsError) as caught:
        optics.get_logs()
    assert caught.value.code == code
    assert says in str(caught.value)


@pytest.mark.parametrize("capabilities", [TIZEN, WEBOS], ids=["tizentv", "lgtv"])
def test_smart_tv_browser_console_logs_and_cursor(monkeypatch, tmp_path, capabilities):
    logs = DeviceLogs()
    optics = session(monkeypatch, tmp_path, capabilities, logs)
    logs.arrive("browser", "console-api 12:10 [player] buffering started", level="INFO")
    logs.arrive("browser", "console-api 12:11 [drm] license renewal retry", level="WARNING")
    logs.arrive("browser", "Uncaught TypeError: Cannot read properties of null", level="SEVERE")
    logs.arrive("browser", "console-api 12:12 [focus] moved to tile 2", level="DEBUG")
    first = optics.get_logs(level="all", since_last_call="true")
    logs.arrive("browser", "Uncaught ReferenceError: playerSdk is not defined", level="SEVERE")
    later = optics.get_logs(level="error", since_last_call="true")
    assert [(r["source"], r["level"]) for r in first] == [
        ("browser", "info"), ("browser", "warning"), ("browser", "error"), ("browser", "debug"),
    ]
    assert [r["message"] for r in later] == ["Uncaught ReferenceError: playerSdk is not defined"]
@pytest.mark.parametrize("capabilities", [MAC2, WINDOWS, LINUX], ids=["mac2", "windows", "linux"])
def test_desktop_logs_for_local_caller_and_refused_for_remote(monkeypatch, tmp_path, capabilities):
    logs = DeviceLogs()
    optics = session(monkeypatch, tmp_path, capabilities, logs, log_types=["syslog"])
    assert optics.app_management.driver.instances[0].supports("read_logs") is True
    logs.arrive("syslog",
                "Dec  3 12:34:56 host App[401] <Notice>: window opened",
                "Dec  3 12:34:57 host App[401] <Error>: failed to save document")
    records = optics.get_logs(level="all", since_last_call="true")
    assert [(r["source"], r["level"]) for r in records] == [("syslog", "info"), ("syslog", "error")]
    assert optics.get_logs(level="all", since_last_call="true") == []
    no_producer_optics = session(monkeypatch, tmp_path / "no-producer", capabilities, DeviceLogs(), log_types=[])
    assert no_producer_optics.app_management.driver.instances[0].supports("read_logs") is False
    remote_optics = session(monkeypatch, tmp_path / "remote", capabilities, DeviceLogs(), log_types=["syslog"], remote_caller=True)
    assert remote_optics.app_management.driver.instances[0].supports("read_logs") is False
    with pytest.raises(OpticsError) as caught:
        remote_optics.get_logs()
    assert caught.value.code == Code.E0501
@pytest.mark.parametrize(("capabilities", "remote_caller", "supported"), [
    pytest.param(ANDROID, False, True, id="android"),
    pytest.param(IOS, False, True, id="ios"),
    pytest.param(TIZEN, False, True, id="tizentv"),
    pytest.param(WEBOS, False, True, id="lgtv"),
    pytest.param(MAC, False, False, id="mac-xa11y-no-producer"),
    pytest.param(WINDOWS, False, False, id="windows-xa11y-no-producer"),
    pytest.param(LINUX, False, False, id="linux-xa11y-no-producer"),
    pytest.param(MAC2, False, True, id="mac2-local"),
    pytest.param(MAC2, True, False, id="mac2-remote"),
    pytest.param({"platformName": "UnknownOS"}, False, False, id="unknown"),
])
def test_platform_profiles_advertise_get_logs_support(monkeypatch, capabilities, remote_caller, supported):
    driver = appium_driver(monkeypatch, AppiumServer(), capabilities, remote_caller=remote_caller)
    assert driver.supports("read_logs") is supported
