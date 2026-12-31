"""The app's and browser's log lines a driver keeps for a session, and the filter Get Logs applies to them."""
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable, Sequence
from datetime import datetime, timezone
from typing import Any, Optional, TypedDict

from optics_framework.common.error import Code, OpticsError
from optics_framework.common.logging_config import internal_logger, mask_log_secrets


class LogRecord(TypedDict):
    timestamp: str
    level: str
    source: str
    message: str


LEVELS = ("debug", "info", "warning", "error")
_MINIMUM = {"all": 0, "debug": 0, "info": 1, "warning": 2, "error": 3}
KEPT_RECORDS = 2000
MESSAGE_CHARS = 2000
# A crash report is shown nearly whole: its backtrace comes after a header longer than a log line's limit.
_SHOWN_CHARS = {"crashlog": 20_000}
# A line is kept longer than it is shown, so a secret that the cut runs through is still whole when Get Logs masks it,
# including one registered after the line arrived.
_KEPT_FACTOR = 4
GET_LOGS = "get_logs"


def log_record(source: str, level: str, message: str, at: Optional[float] = None) -> LogRecord:
    """A log line; ``at`` is seconds since the epoch, the time it arrived when the backend gives none."""
    message = message[:_KEPT_FACTOR * _shown_chars(source)]
    stamp = datetime.fromtimestamp(time.time() if at is None else at, tz=timezone.utc)
    return {"timestamp": stamp.isoformat(timespec="milliseconds"), "level": level, "source": source, "message": message}


class SessionLog:
    """A driver's log lines, the newest ``kept``, and where the last since-last-call read ended.

    It lives on the driver because ``optics serve`` and MCP build the keyword objects again for every call.
    """

    def __init__(self, kept: int = KEPT_RECORDS):
        self._records: deque[LogRecord] = deque(maxlen=kept)
        self._lock = threading.RLock()  # A drain can narrow the buffered history once the app is identified.
        self._added = 0
        self._read_to = 0

    def add(self, records: Iterable[LogRecord]) -> None:
        with self._lock:
            self._extend(records)

    def drain(self, fetch: Callable[[], Iterable[LogRecord]]) -> None:
        """Add what ``fetch`` reads from a backend that hands each line out once, so two readers never split one read."""
        with self._lock:
            self._extend(fetch())

    def retain(self, keep: Callable[[LogRecord], bool]) -> None:
        """Filter buffered lines without moving unread lines across the last incremental read."""
        with self._lock:
            retained: deque[LogRecord] = deque(maxlen=self._records.maxlen)
            first = self._added - len(self._records) + 1
            for position, record in enumerate(self._records, first):
                if keep(record):
                    retained.append(record)
                elif position > self._read_to:
                    self._added -= 1
            self._records = retained

    def read(self, since_last_call: bool) -> list[LogRecord]:
        """The kept lines, oldest first; with ``since_last_call`` only those added after the last such read."""
        with self._lock:
            records = list(self._records)
            if not since_last_call:
                return records
            new, self._read_to = self._added - self._read_to, self._added
        if new > len(records):
            internal_logger.warning(
                "[Get Logs] %d log lines arrived since the last read and were dropped; only the newest %d are kept",
                new - len(records), len(records),
            )
        return records[len(records) - min(new, len(records)):]

    def _extend(self, records: Iterable[LogRecord]) -> None:
        for record in records:
            self._records.append(record)
            self._added += 1


def select_logs(
    records: Sequence[LogRecord], level: str, contains: Optional[str], max_lines: str | int, since_last_call: bool,
) -> list[LogRecord]:
    """The newest ``max_lines`` of ``records`` at ``level`` or above that hold ``contains``, secrets masked first."""
    minimum, count = check_log_options(level, max_lines)
    # Masking before shortening, so the cut leaves no part of a secret, and before matching, so contains=<a guess>
    # cannot tell whether a secret was logged.
    chosen = [
        {**record, "message": _shorten(_masked(record["message"], record["source"]), _shown_chars(record["source"]))}
        for record in records if LEVELS.index(record["level"]) >= minimum
    ]
    if contains:
        needle = contains.casefold()
        chosen = [record for record in chosen if needle in record["message"].casefold()]
    if since_last_call and len(chosen) > count:
        internal_logger.warning(
            "[Get Logs] max_lines=%d left out %d older matching lines, which a later since_last_call read will not return",
            count, len(chosen) - count,
        )
    return chosen[-count:]


def format_log_rows(keyword: str, value: Any, max_chars: int) -> Optional[list[str]]:
    """Get Logs' records as a heading and a row per line, the newest whole rows that fit, with the heading and the line
    breaks, in ``max_chars``; ``None`` for any other keyword's value, which each surface shows its own way.

    They come oldest first and the newest matter most, such as a crash that just happened; a row is the message after
    its level and source, not the record's dict, which takes twice the room. Their order gives the time. A row too long
    for the room is cut and ends with "…", so even the newest line alone fits.
    """
    if keyword != GET_LOGS or not isinstance(value, list):
        return None
    rows = [
        f"  {record.get('level')} {record.get('source')}: {' '.join(str(record.get('message', '')).split())}"
        for record in value if isinstance(record, dict)
    ]
    # Room left by the longest heading these rows can get: its "0" stands for up to len(rows) shown.
    room = max_chars - len(_log_heading(len(rows), 0)) - (len(str(len(rows))) - 1) - 1
    width = min(MESSAGE_CHARS, room)
    shown: list[str] = []
    used = 0
    for row in reversed(rows):
        if len(row) > width:
            row = row[:width - 1] + "…"
        if used + len(row) > room:
            break
        shown.append(row)
        used += len(row) + 1
    return [_log_heading(len(rows), len(shown)), *reversed(shown)]


def _log_heading(total: int, shown: int) -> str:
    head = f"{total} log lines, oldest first"
    if shown < total:
        head += f"; the newest {shown} shown. Narrow with level, contains or since_last_call to see the rest"
    return head


def check_log_options(level: str, max_lines: str | int) -> tuple[int, int]:
    """The lowest level and the line count Get Logs asks for; E0403 for either one that is not usable."""
    minimum = _MINIMUM.get(str(level).strip().lower())
    if minimum is None:
        raise OpticsError(Code.E0403, f"Unknown log level '{level}'. Use error, warning, info or all")
    return minimum, _line_count(max_lines)


def _masked(message: str, source: str) -> str:
    # A line this long was cut by log_record: a secret that cut ran through is left as a prefix no exact match finds.
    return mask_log_secrets(message, cut=len(message) >= _KEPT_FACTOR * _shown_chars(source))


def _shown_chars(source: str) -> int:
    return _SHOWN_CHARS.get(source, MESSAGE_CHARS)


def _shorten(message: str, chars: int) -> str:
    return message[:chars] + "…" if len(message) > chars else message


def _line_count(max_lines: str | int) -> int:
    try:
        count = int(str(max_lines).strip())
    except ValueError:
        count = 0
    if count < 1:
        raise OpticsError(Code.E0403, f"max_lines must be a whole number of at least 1, not '{max_lines}'")
    return count
