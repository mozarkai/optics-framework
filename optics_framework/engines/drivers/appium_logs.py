"""The device logs the Appium server captures, as Get Logs records: logcat on Android, the system and crash logs on iOS,
each cut to the app the session names by a filter that reads raw lines, whichever transport brought them."""
import re
from typing import Any, Optional

from optics_framework.common.session_logs import LogRecord, log_record

# The log types each platform's Appium driver captures from the session's start, read in this order.
LOG_TYPES = {"android": ("logcat",), "ios": ("syslog", "crashlog")}
# The capability that turns each platform's capture off, named when no log type can be read.
SKIP_CAPTURE = {"android": "appium:skipLogcatCapture", "ios": "appium:skipLogCapture"}
# Why a session that names no app reads every app's lines, which a remote caller is refused.
WHOLE_DEVICE = {
    "android": "the session names no app (appium:appPackage), so logcat holds every app on the device",
    "ios": "the session names no app (appium:bundleId), so the iOS system and crash logs hold every app on the device",
}

# UiAutomator2 hands logcat out in threadtime format ("12-03 12:34:56.789  1234  1250 E Tag: text"), older
# servers in brief format ("E/Tag( 1234): text"); both sent the entry's own level as ALL.
_LOGCAT = re.compile(r"^\d\d-\d\d\s+[\d:.]+\s+\d+\s+\d+\s+([VDIWEFA])\s|^([VDIWEFA])/")
_LOGCAT_LEVELS = {"V": "debug", "D": "debug", "I": "info", "W": "warning", "E": "error", "F": "error", "A": "error"}
# A real device's syslog marks the level as <Error>; a simulator's compact log stream as a type column after the time.
_SYSLOG = re.compile(r"<(Debug|Info|Notice|Default|Warning|Error|Fault|Critical)>|^\S+ \S+\s+(Db|Df|I|E|F)\s")
_SYSLOG_LEVELS = {
    "Debug": "debug", "Db": "debug", "Info": "info", "I": "info", "Notice": "info", "Default": "info", "Df": "info",
    "Warning": "warning", "Error": "error", "E": "error", "Fault": "error", "F": "error", "Critical": "error",
}
# The process id that writes a threadtime or brief logcat line.
_LOGCAT_PID = re.compile(r"^\d\d-\d\d\s+[\d:.]+\s+(\d+)\s|^[VDIWEFA]/[^(]*\(\s*(\d+)\)")
# The tag of a threadtime or brief logcat line. ActivityManager writes the lines that start and end an app's processes,
# and another line may quote one, as a page source can. UiAutomator2's own server logs under "appium", each reply whole.
_THREADTIME_TAG = re.compile(r"^\d\d-\d\d\s+[\d:.]+\s+\d+\s+\d+\s+[VDIWEFA]\s+([^\s:]+)\s*:")
_BRIEF_TAG = re.compile(r"^[VDIWEFA]/([^\s(:]+)\s*[(:]")
# The process and process id that write a syslog line: a device's "Dec  3 12:34:56 iPhone Shop(UIKitCore)[880] <Error>:"
# (the device name may hold spaces, so the process is the word before "[pid]") or a simulator's compact
# "2026-12-03 12:34:58.000 Df Shop[880:1a2b]" (the process may hold spaces there).
_SYSLOG_WRITER = re.compile(
    r"^[A-Z][a-z]{2} [ \d]\d [\d:]{8} .*?([^\s(\[]+)(?:\([^)]*\))?\[(\d+)\] <\w+>:"
    r"|^\d{4}-\d\d-\d\d [\d:.]+(?:[+-]\d{4})?\s+[A-Za-z]{1,2}\s+(.+?)\[(\d+):[0-9a-fx]+\]"
)
# The system processes that launch and track apps, naming each by bundle id with its process id.
_SYSLOG_LAUNCHERS = frozenset({"runningboardd", "SpringBoard"})
# The process id that ends each process a launcher's line names: "[app<com.shop.ios(501)>:880]", "[anon<sh>(501):901]",
# "[xpcservice<...>{...}[uuid:...]:902:902]".
_TRACKED_PID = re.compile(r"[>)}\]]:(?:\d+:)?(\d+)\]")
# The process that runs WebDriverAgent, whose lines quote the app it drives.
_SYSLOG_DRIVER = "WebDriverAgentRunner"
# The level a server that parses its lines itself gives, in Selenium's names.
_ENTRY_LEVELS = {"SEVERE": "error", "WARNING": "warning", "INFO": "info", "FINE": "debug", "DEBUG": "debug"}


def appium_record(kind: str, entry: dict[str, Any]) -> LogRecord:
    """One entry of ``driver.get_log(kind)``, with its level read from the line when the server sent ALL."""
    message = str(entry.get("message", ""))
    stamp = entry.get("timestamp")
    at = stamp / 1000 if isinstance(stamp, (int, float)) else None
    level = device_log_level(kind, message) or _ENTRY_LEVELS.get(str(entry.get("level", "")).upper(), "info")
    return log_record(kind, level, message, at)


def device_log_level(kind: str, line: str) -> Optional[str]:
    """Log level of a raw ``logcat``, ``syslog``, or ``crashlog`` line (independent of Appium), or ``None``."""
    if kind == "crashlog":
        return "error"
    pattern, levels = (_LOGCAT, _LOGCAT_LEVELS) if kind == "logcat" else (_SYSLOG, _SYSLOG_LEVELS)
    found = pattern.search(line)
    return levels[found.group(1) or found.group(2)] if found else None


def _writer(line: str) -> str | None:
    """The process id that wrote a logcat line, or None when its format shows none."""
    found = _LOGCAT_PID.search(line)
    return (found.group(1) or found.group(2)) if found else None


class AppLogcat:
    """Filter logcat to one app's PIDs (from ActivityManager start/crash lines) and mentions, excluding Appium server replies.

    Other apps flood device logcat enough to push crashes out; until a PID is seen, all lines are kept.

    An ``own_only`` reader gets only lines whose process id is the app's: any app can write a line naming the package,
    and a line with no process id cannot be traced to its writer, so until a process id is seen it gets none.
    """

    def __init__(self, package: str):
        name = re.escape(package)
        self._started = re.compile(rf"Start proc (\d+):{name}(?::[\w.]+)?/|Process: {name}(?::[\w.]+)?, PID: (\d+)")
        self._named = re.compile(rf"(?<![\w.]){name}(?!\w|\.\w)")
        # Android may give a process id to another app once the app's process has died, so a dead one stops counting.
        self._ended = re.compile(rf"Process {name}(?::[\w.]+)? \(pid (\d+)\) has died|Killing (\d+):{name}(?::[\w.]+)?/")
        self._pids: set[str] = set()
        self._seen = False

    def lines(self, records: list[LogRecord], own_only: bool = False) -> list[LogRecord]:
        """The app's lines of one read, in order; a process id learned anywhere in it counts from the start of the
        read, so the "FATAL EXCEPTION" line of a crash is kept although the line naming its process comes after it,
        and stops counting after the line that says the process ended."""
        if own_only:
            return self._own_lines(records)
        started = [self._started.search(record["message"]) for record in records]
        pids = self._pids | {found.group(1) or found.group(2) for found in started if found}
        self._seen = self._seen or bool(pids)
        if not self._seen:
            return records
        kept = []
        for record, found in zip(records, started):
            if found:
                pids.add(found.group(1) or found.group(2))
            if self._is_the_apps(record["message"], pids):
                kept.append(record)
            self._end(record["message"], pids)
        self._pids = pids
        return kept

    def _own_lines(self, records: list[LogRecord]) -> list[LogRecord]:
        """Only the lines the app's processes wrote, for a reader that must not see another app's. An id from "Start
        proc" counts only on ActivityManager's line, and from that line on, since before it the id may still have been
        another app's. An id from a crash
        report counts only when its own process wrote the report, since another may claim any id, and only back to
        that crash's "FATAL EXCEPTION"."""
        pids, kept = set(self._pids), set()
        for index, record in enumerate(records):
            line = record["message"]
            found = self._started.search(line)
            started, crashed = (found.group(1), found.group(2)) if found else (None, None)
            if (started and _tag(line) == "ActivityManager") or (crashed and crashed == _writer(line)):
                pids.add(started or crashed)
                kept.update(_crash_report(records, index) if crashed else ())
            if _writer(line) in pids:
                kept.add(index)
            self._end(line, pids)
        self._pids = pids
        self._seen = self._seen or bool(pids)
        return [record for index, record in enumerate(records) if index in kept]

    def _end(self, line: str, pids: set[str]) -> None:
        if _tag(line) == "ActivityManager" and (ended := self._ended.search(line)):
            pids.discard(ended.group(1) or ended.group(2))

    def _is_the_apps(self, line: str, pids: set[str]) -> bool:
        writer = _writer(line)
        if writer in pids:
            return True
        # A line with no process id (logcatFormat raw, tag, time, ...) cannot be told apart.
        if writer is None:
            return True
        return self._named.search(line) is not None and _tag(line) != "appium"


def _tag(line: str) -> str | None:
    found = _THREADTIME_TAG.match(line) or _BRIEF_TAG.match(line)
    return found.group(1) if found else None


def _crash_report(records: list[LogRecord], index: int) -> list[int]:
    """The earlier lines of the crash report whose "Process: package, PID: N" line is at ``index``: process N's lines
    back to its "FATAL EXCEPTION", or none when the read holds no such line."""
    pid, lines = _writer(records[index]["message"]), []
    for back in range(index - 1, -1, -1):
        message = records[back]["message"]
        if _writer(message) == pid:
            lines.append(back)
            if "FATAL EXCEPTION" in message:
                return lines
    return []


def _syslog_writer(line: str) -> tuple[str | None, str | None]:
    """The process name and process id that wrote a syslog line, or Nones when its format shows none."""
    found = _SYSLOG_WRITER.match(line)
    if not found:
        return None, None
    return (found.group(1) or found.group(3)).strip(), found.group(2) or found.group(4)


class AppSyslog:
    """Filter iOS syslog to the app's process ids and the lines naming its bundle id, as AppLogcat filters logcat.

    The session names the app by bundle id, but syslog names a process by its executable (CFBundleExecutable), which
    the bundle id does not give ("com.shop.ios" may run as "Shop"). RunningBoard and FrontBoard write the bundle id with
    the process id when they launch or track the app ("[app<com.shop.ios(...)>:880]"), so the id comes from those lines.
    An id counts only from a line runningboardd or SpringBoard wrote, as any app can quote one. Until one is seen, all
    lines are kept.

    iOS may give a process id to another app once the app's process has ended, so an id stops counting at the line that
    says so, or that names another process with it. Later lines may still quote the ended process, so the id counts
    again only once RunningBoard tracks a new process of the app under it.

    An ``own_only`` reader gets only lines the app's process ids wrote, from the line that gave the id on.
    """

    def __init__(self, bundle_id: str):
        name = re.escape(bundle_id)
        # RunningBoard writes "app<com.shop.ios(UUID)>", "app<application.com.shop.ios.1234.5678(501)>" or "app<...((null))>".
        process = rf"\[app<(?:application\.)?{name}(?:\.\d+\.\d+)?(?:\([^<>]*\))?>:(\d+)\]"
        self._launched = re.compile(process)
        self._tracked = re.compile(rf"Now tracking process: {process}|{process} Now tracking process")
        self._exited = re.compile(rf"Removing process: {process}|{process} (?:termination reported by|Process exited)")
        self._named = re.compile(rf"(?<![\w.]){name}(?!\w|\.\w)")
        self._pids: set[str] = set()
        self._ended: set[str] = set()
        self._seen = False

    def lines(self, records: list[LogRecord], own_only: bool = False) -> list[LogRecord]:
        """The app's lines of one read, in order; a process id learned anywhere in it counts from the start of the
        read, since the app may write before RunningBoard's line about it arrives."""
        if own_only:
            return self._own_lines(records)
        for record in records:
            if _syslog_writer(record["message"])[0] in _SYSLOG_LAUNCHERS:
                self._pids |= set(self._launched.findall(record["message"])) - self._ended
        self._seen = self._seen or bool(self._pids)
        if not self._seen:
            return records
        kept = []
        for record in records:
            self._follow(record["message"])
            if self._is_the_apps(record["message"]):
                kept.append(record)
        return kept

    def _own_lines(self, records: list[LogRecord]) -> list[LogRecord]:
        kept = []
        for record in records:
            self._follow(record["message"])
            if _syslog_writer(record["message"])[1] in self._pids:
                kept.append(record)
        return kept

    def _follow(self, line: str) -> None:
        """Start or stop counting the process ids a launcher's line gives to the app, to another process or to none."""
        if _syslog_writer(line)[0] not in _SYSLOG_LAUNCHERS:
            return
        if tracked := self._tracked.search(line):
            self._ended.discard(tracked.group(1) or tracked.group(2))
        launched = set(self._launched.findall(line))
        # An id of the app's that this line gives another process: the app's own ended, though no line said so.
        self._ended |= self._pids & set(_TRACKED_PID.findall(line)) - launched
        if exited := self._exited.search(line):
            self._ended.add(exited.group(1) or exited.group(2))
        self._pids = (self._pids | launched) - self._ended
        self._seen = self._seen or bool(launched)

    def _is_the_apps(self, line: str) -> bool:
        process, pid = _syslog_writer(line)
        # A line with no process id cannot be told apart.
        if pid is None or pid in self._pids:
            return True
        named = self._named.search(line) or self._launched.search(line)
        return named is not None and not str(process).startswith(_SYSLOG_DRIVER)


class AppCrashReports:
    """iOS crash reports, cut to the app's for a reader that must not see another app's; any other reader gets all.

    The report's header names the crashed app's bundle id: an .ips report's first line is a JSON object with
    "bundleID", a .crash report's header (up to its first blank line) has "Identifier:". The rest of a report can
    quote what the app wrote, so only the header counts.
    """

    def __init__(self, bundle_id: str):
        name = re.escape(bundle_id)
        self._ips = re.compile(rf'^\{{.*"bundleID"\s*:\s*"{name}"')
        self._crash = re.compile(rf"^Identifier:\s+{name}\s*$", re.MULTILINE)

    def lines(self, records: list[LogRecord], own_only: bool = False) -> list[LogRecord]:
        return [record for record in records if not own_only or self._names_the_app(record["message"])]

    def _names_the_app(self, report: str) -> bool:
        return bool(self._ips.match(report.partition("\n")[0]) or self._crash.search(report.split("\n\n", 1)[0]))


AppScope = AppLogcat | AppSyslog | AppCrashReports
# The filter that cuts each log type to the app the session names; the session's whole device without one.
APP_SCOPES: dict[str, type[AppScope]] = {"logcat": AppLogcat, "syslog": AppSyslog, "crashlog": AppCrashReports}
