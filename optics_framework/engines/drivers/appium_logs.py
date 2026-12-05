"""The device logs the Appium server captures, as Get Logs records: logcat on Android, the system and crash logs on iOS."""
import re
from typing import Any, Optional

from optics_framework.common.session_logs import LogRecord, log_record

# The log types each platform's Appium driver captures from the session's start, read in this order.
LOG_TYPES = {"android": ("logcat",), "ios": ("syslog", "crashlog")}
# The capability that turns each platform's capture off, named when no log type can be read.
SKIP_CAPTURE = {"android": "appium:skipLogcatCapture", "ios": "appium:skipLogCapture"}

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
# ActivityManager writes the lines that start and end an app's processes; another line may quote one, as a page source can.
_ACTIVITY_MANAGER = re.compile(r"^\d\d-\d\d\s+[\d:.]+\s+\d+\s+\d+\s+[VDIWEFA]\s+ActivityManager\s*:|^[VDIWEFA]/ActivityManager\s*[(:]")
# UiAutomator2's own server logs under the tag "appium", each reply whole: a page source names the app it shows.
_APPIUM_SERVER = re.compile(r"^\d\d-\d\d\s+[\d:.]+\s+\d+\s+\d+\s+[VDIWEFA]\s+appium\s*:|^[VDIWEFA]/appium\s*\(")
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
    """The level a raw ``logcat``, ``syslog`` or ``crashlog`` line carries, or None when it shows none.

    It knows nothing of Appium, so a reader that gets the lines another way, such as ``adb logcat -v threadtime``,
    parses them the same.
    """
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
    """Keeps the logcat lines of one app: those its processes write, and those another process writes naming it,
    such as ActivityManager's, but not the Appium server's, whose replies name it in every page source.

    Logcat holds every app on the device, and on a real one other apps write hundreds of lines a minute, enough to
    push a crash out of the newest lines Get Logs returns. The app's process ids come from the lines ActivityManager
    writes when it starts one ("Start proc 7823:in.app/u0a190") and from a crash report ("Process: in.app, PID:
    7823"). Until one of them has been seen, such as when the session attached to an app already running, every
    line is kept, since none can be told apart.

    A reader that must see only the app's own lines (``own_only``) gets only those its processes write. Only the
    process id tells who wrote a line: any app can write one naming the package, and a line with no process id
    (logcatFormat raw, tag, ...) cannot be traced to its writer. Until a process id is seen, it gets none.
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
        proc" counts from that line on, since before it the id may still have been another app's. An id from a crash
        report counts only when its own process wrote the report, since another may claim any id, and only back to
        that crash's "FATAL EXCEPTION"."""
        pids, kept = set(self._pids), set()
        for index, record in enumerate(records):
            line = record["message"]
            found = self._started.search(line)
            if found and (found.group(1) or found.group(2) == _writer(line)):
                pids.add(found.group(1) or found.group(2))
                kept.update(_crash_report(records, index) if found.group(2) else ())
            if _writer(line) in pids:
                kept.add(index)
            self._end(line, pids)
        self._pids = pids
        self._seen = self._seen or bool(pids)
        return [record for index, record in enumerate(records) if index in kept]

    def _end(self, line: str, pids: set[str]) -> None:
        if _ACTIVITY_MANAGER.search(line) and (ended := self._ended.search(line)):
            pids.discard(ended.group(1) or ended.group(2))

    def _is_the_apps(self, line: str, pids: set[str]) -> bool:
        writer = _writer(line)
        if writer in pids:
            return True
        # A line with no process id (logcatFormat raw, tag, time, ...) cannot be told apart.
        if writer is None:
            return True
        return self._named.search(line) is not None and _APPIUM_SERVER.search(line) is None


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
