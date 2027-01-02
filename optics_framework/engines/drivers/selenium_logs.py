"""Console messages and uncaught errors of a Selenium session, read over WebDriver BiDi's log.entryAdded."""

import threading
import time
from collections import deque
from collections.abc import Callable
from contextlib import suppress
from typing import Any, Optional

from optics_framework.common.logging_config import internal_logger
from optics_framework.common.session_logs import KEPT_RECORDS, LogRecord, log_record

_LEVELS = {"debug": "debug", "info": "info", "warn": "warning", "error": "error"}
# The end of the name Python gives the thread of each Selenium event callback, whose function is _callback.
_CALLBACK_THREAD = "(_callback)"
# How long a read waits for the callbacks that have started; each only stores its entry.
_CALLBACKS_S = 2.0


def _field(entry: Any, *names: str) -> Any:
    """A log entry's field from Selenium's dataclass, whose name differs across Selenium versions, or from the raw dict."""
    for name in names:
        value = entry.get(name) if isinstance(entry, dict) else getattr(entry, name, None)
        if value is not None:
            return value
    return None


def _stack(entry: Any) -> str:
    """The entry's stack as a JavaScript error's stack writes it, from BiDi's zero-based line and column numbers."""
    stack = _field(entry, "stack_trace", "stacktrace", "stackTrace")
    frames = (stack.get("callFrames") if isinstance(stack, dict) else None) or []
    lines = []
    for frame in frames:
        where = f"{frame.get('url', '')}:{int(frame.get('lineNumber', 0)) + 1}:{int(frame.get('columnNumber', 0)) + 1}"
        name = frame.get("functionName")
        lines.append(f"\n    at {name} ({where})" if name else f"\n    at {where}")
    return "".join(lines)


def _record(source: str, entry: Any) -> LogRecord:
    message = str(_field(entry, "text") or "")
    if source == "pageerror":
        message += _stack(entry)
    at = _field(entry, "timestamp")
    return log_record(
        source, _LEVELS.get(str(_field(entry, "level")), "info"), message,
        at / 1000 if isinstance(at, (int, float)) else None,
    )


class BidiLogSource:
    """Keeps a Selenium session's console messages (source console) and uncaught errors (source pageerror).

    Selenium runs each event callback on a thread of its own, so two entries can arrive out of order; they wait here
    until a read, which first lets the browser deliver what it sent before and the callbacks store it, then takes them
    in the browser's order. Each session has its own buffer, so a callback that outlives its session reaches no other.
    """

    def __init__(self) -> None:
        self._pending: deque[tuple[float, LogRecord]] = deque(maxlen=KEPT_RECORDS)
        self._lock = threading.Lock()
        self._removals: list[Callable[[], Any]] = []
        self._contexts: Any = None
        # The timestamp of the newest line taken.
        self.taken_to = ""
        self.unavailable: Optional[str] = "no Selenium session has started"

    def attach(self, driver: Any, refuse_endpoint: Callable[[str], Any] = lambda _url: None) -> None:
        """Keep the console of ``driver``'s session, or record why its WebDriver server cannot report it.

        ``refuse_endpoint`` raises for a BiDi URL the session may not connect to; the server chose that URL."""
        self._pending = deque(maxlen=KEPT_RECORDS)
        self.taken_to = ""
        try:
            refuse_endpoint(str(driver.capabilities.get("webSocketUrl") or ""))
            script = driver.script
            console = script.add_console_message_handler(self._keeping("console"))
            self._removals.append(lambda: script.remove_console_message_handler(console))
            errors = script.add_javascript_error_handler(self._keeping("pageerror"))
            self._removals.append(lambda: script.remove_javascript_error_handler(errors))
            self._contexts = driver.browsing_context
        except Exception as e:  # the console is optional, so it never stops a session from starting
            internal_logger.debug("[Selenium] The console is not read over WebDriver BiDi: %s", e)
            self.detach()
            self.unavailable = f"the WebDriver server did not open a WebDriver BiDi connection: {e}"
            return
        self.unavailable = None

    def detach(self) -> None:
        """Stop reading; it must run before quit() closes the BiDi connection that unsubscribing uses."""
        removals, self._removals, self._contexts = self._removals, [], None
        self.unavailable = "the Selenium session has ended"
        for remove in reversed(removals):
            with suppress(Exception):  # the connection is gone already
                remove()

    def take(self) -> list[LogRecord]:
        """The lines that arrived since the last take, oldest first; raises when the BiDi connection has failed."""
        contexts = self._contexts
        if contexts is not None:
            # The browser sends the entries it logged before its reply to this command.
            contexts.get_tree(max_depth=0)
        return self._arrived()

    def give_up(self, error: Exception) -> list[LogRecord]:
        """Read no more in this session, as ``take`` raised ``error``; returns the lines that did arrive."""
        internal_logger.debug("[Selenium] The console is no longer read over WebDriver BiDi: %s", error)
        self._contexts = None
        self.unavailable = f"the WebDriver BiDi connection failed: {error}"
        return self._arrived()

    def _arrived(self) -> list[LogRecord]:
        self._await_callbacks()
        with self._lock:
            taken = sorted(self._pending, key=lambda pending: pending[0])
            self._pending.clear()
        records = [record for _, record in taken]
        self.taken_to = max([self.taken_to, *(record["timestamp"] for record in records)])
        return records

    @staticmethod
    def _await_callbacks() -> None:
        """Wait for the callbacks of the entries received so far: Selenium starts each one's thread before it reads the
        browser's next message, but does not wait for it."""
        deadline = time.monotonic() + _CALLBACKS_S
        for thread in threading.enumerate():
            if thread.name.endswith(_CALLBACK_THREAD) and thread.is_alive():
                thread.join(max(0.0, deadline - time.monotonic()))

    def _keeping(self, source: str) -> Callable[[Any], None]:
        pending = self._pending

        def keep(entry: Any) -> None:
            stamp = _field(entry, "timestamp")
            with self._lock:
                pending.append((stamp if isinstance(stamp, (int, float)) else float("inf"), _record(source, entry)))

        return keep
