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
IOS_WITHOUT_APP = {key: value for key, value in IOS.items() if key != "appium:bundleId"}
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
    pytest.param(IOS_WITHOUT_APP, "syslog", "appium:bundleId", id="ios naming no app"),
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


# The app "in.app" runs as the executable "Shop": syslog names the process, never the bundle id, so only RunningBoard's
# and FrontBoard's lines tie the two together through the process id.
DEVICE_SYSLOG = [
    "Dec 21 10:52:16 Moksh's iPhone MobileMail(CoreData)[901] <Notice>: fetched 3 messages",
    "Dec 21 10:52:17 Moksh's iPhone runningboardd(RunningBoard)[33] <Notice>: Executing launch request for application<in.app> (FBApplicationProcess)",
    "Dec 21 10:52:17 Moksh's iPhone Shop(UIKitCore)[880] <Notice>: scene will connect",
    "Dec 21 10:52:17 Moksh's iPhone runningboardd(RunningBoard)[33] <Notice>: [app<application.in.app.4431.4432(501)>:880] Now tracking process.",
    "Dec 21 10:52:17 Moksh's iPhone SpringBoard(FrontBoard)[57] <Notice>: [app<application.in.app.4431.4432(501)>:880] Bootstrap success!",
    "Dec 21 10:52:18 Moksh's iPhone Shop(CFNetwork)[880] <Error>: Task <5C1D>.<1> finished with error [-1001]",
    "Dec 21 10:52:18 Moksh's iPhone WebDriverAgentRunner-Runner[700] <Notice>: Getting the state of in.app",
    "Dec 21 10:52:18 Moksh's iPhone MobileMail(CoreData)[901] <Error>: sync failed",
    "Dec 21 10:52:23 Moksh's iPhone SpringBoard(FrontBoard)[57] <Notice>: Application 'UIKitApplication:in.app[2c1e][rb-legacy]' exited abnormally via signal 6 (Abort trap: 6)",
]
SIMULATOR_SYSLOG = [
    "2026-12-21 10:52:16.900 Df MobileMail[901:2b3c] (CoreData) fetched 3 messages",
    "2026-12-21 10:52:17.000 Df Shop[880:1a2b] (UIKitCore) scene will connect",
    "2026-12-21 10:52:17.082 Df runningboardd[33:1c2] [com.apple.runningboard:process] [app<in.app(5B1E8E05-2C1E-4F3A-9D2B-77A0C1D2E3F4)>:880] Now tracking process.",
    "2026-12-21 10:52:18.100 E  Shop[880:1a2b] [in.app:net] Task <5C1D>.<1> finished with error [-1001]",
    "2026-12-21 10:52:18.200 Df WebDriverAgentRunner-Runner[700:9f1] (XCTestCore) Getting the state of in.app",
    "2026-12-21 10:52:18.300 E  MobileMail[901:2b3c] (CoreData) sync failed",
]


@pytest.mark.parametrize(("lines", "kept"), [
    pytest.param(DEVICE_SYSLOG, [1, 2, 3, 4, 5, 8], id="device"),
    pytest.param(SIMULATOR_SYSLOG, [1, 2, 3], id="simulator"),
])
def test_ios_syslog_keeps_the_apps_process_lines_though_it_runs_under_another_name(monkeypatch, tmp_path, lines, kept):
    logs = DeviceLogs()
    optics = session(monkeypatch, tmp_path, IOS, logs)
    logs.arrive("syslog", *lines)
    assert [r["message"] for r in optics.get_logs(level="all")] == [lines[index] for index in kept]


def ips_report(bundle, process, reason):
    """An .ips crash report: a one-line JSON header, then the report as JSON."""
    header = f'{{"app_name":"{process}","bug_type":"309","os_version":"iPhone OS 18.1 (22B83)","bundleID":"{bundle}","name":"{process}"}}'
    return header + f'\n{{\n  "procName" : "{process}",\n  "pid" : 880,\n  "exception" : {{"type":"EXC_CRASH","signal":"SIGABRT"}},\n  "reason" : "{reason}"\n}}'


def test_a_remote_ios_session_gets_only_the_lines_and_crash_reports_of_its_app(monkeypatch, tmp_path):
    logs = DeviceLogs()
    optics = session(monkeypatch, tmp_path, IOS, logs, remote=True)
    # Any app can write a line naming the bundle id or quoting RunningBoard; only runningboardd's and SpringBoard's count.
    forged = ["Dec 21 10:52:16 Moksh's iPhone MobileMail[901] <Notice>: [app<in.app>:901] Now tracking process.",
              "Dec 21 10:52:16 Moksh's iPhone MobileMail[901] <Notice>: token for in.app: 4111"]
    logs.arrive("syslog", *forged, "Dec 21 10:52:16 Moksh's iPhone Shop(UIKitCore)[880] <Notice>: before tracking")
    before = optics.get_logs(level="all", since_last_call="true")
    logs.arrive("syslog", *DEVICE_SYSLOG, *forged)
    own_report = ips_report("in.app", "Shop", "abort() called")
    other_report = ("Incident Identifier: 9F3A\nProcess:             MobileMail [901]\nIdentifier:          com.apple.mobilemail\n\n"
                    "Application Specific Information:\nIdentifier:          in.app\n")
    logs.arrive("crashlog", other_report, own_report, ips_report("com.apple.mobilemail", "MobileMail", '\\"bundleID\\":\\"in.app\\"'))

    assert before == []
    # The app's process id counts from RunningBoard's line on, as an id may have been another process's before it.
    assert [r["message"] for r in optics.get_logs(level="all", since_last_call="true")] == [DEVICE_SYSLOG[5], own_report]


TRACKED = "2026-12-21 10:52:17.082 Df runningboardd[33:1c2] [com.apple.runningboard:ttl] Now tracking process: [app<in.app(501)>:880]"
OWN = "2026-12-21 10:52:18.100 E  Shop[880:1a2b] own line"
REUSED = "2026-12-21 10:58:03.000 Df MobileMail[880:77aa] (CoreData) token for alice: 4111"
LATE = "2026-12-21 10:57:00.100 Df runningboardd[33:1c2] [com.apple.runningboard:ttl] Invalidating assertion 33-33-9 (target:[app<in.app(501)>:880]) from originator [osservice<com.apple.SpringBoard>:57]"


@pytest.mark.parametrize("gone", [
    pytest.param("runningboardd[33:1c2] [com.apple.runningboard:ttl] [app<in.app(501)>:880] termination reported by launchd (0, 0, 0)", id="terminated"),
    pytest.param("runningboardd[33:1c2] [com.apple.runningboard:process] Removing process: [app<in.app(501)>:880]", id="removed"),
    pytest.param("SpringBoard[57:1c2] [com.apple.FrontBoard:Process] [app<in.app(501)>:880] Process exited: <RBSProcessExitContext| voluntary>.", id="exited"),
    pytest.param("runningboardd[33:1c2] [com.apple.runningboard:ttl] Now tracking process: [app<com.apple.mobilemail(501)>:880]", id="given to another app"),
    pytest.param("runningboardd[33:1c2] [com.apple.runningboard:ttl] Now tracking process: [xpcservice<com.apple.Mail([app<com.apple.mobilemail(501)>:901])(501)>{vt hash: 0}[uuid:5B1E]:880:880]", id="given to a service"),
])
@pytest.mark.parametrize("remote", [True, False], ids=["remote", "local"])
def test_an_ios_process_id_stops_counting_when_the_apps_process_ends(monkeypatch, tmp_path, gone, remote):
    logs = DeviceLogs()
    optics = session(monkeypatch, tmp_path, IOS, logs, remote=remote)

    def read(*lines):
        logs.arrive("syslog", *lines)
        return [r["message"] for r in optics.get_logs(level="all", since_last_call="true") if "runningboardd" not in r["message"]]

    # Another process's end leaves the app's id alone, also when that process is a service the app hosts.
    helper = "2026-12-21 10:53:00.000 Df runningboardd[33:1c2] [com.apple.runningboard:ttl] [xpcservice<com.apple.WebKit.WebContent([app<in.app(501)>:880])(501)>{vt hash: 0}[uuid:77A0]:902:902] termination reported by launchd (0, 0, 0)"
    assert read(TRACKED, OWN, helper, OWN) == [OWN, OWN]
    # RunningBoard still quotes the ended process after its end, which must not bring the id back.
    assert REUSED not in read(f"2026-12-21 10:57:00.000 Df {gone}", LATE, REUSED)
    assert read(LATE, REUSED) == []
    # The app's next process may get the same id.
    assert read(TRACKED, OWN) == [OWN]


def test_a_local_ios_session_learns_a_process_id_only_from_a_launcher(monkeypatch, tmp_path):
    logs = DeviceLogs()
    optics = session(monkeypatch, tmp_path, IOS, logs)
    forged = "2026-12-21 10:52:16.900 Df MobileMail[901:2b3c] [app<in.app(X)>:901] Now tracking process."
    logs.arrive("syslog", forged, OWN)
    # No launcher has named the app's process yet, so every line is kept, the app's own among them.
    assert [r["message"] for r in optics.get_logs(level="all")] == [forged, OWN]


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
