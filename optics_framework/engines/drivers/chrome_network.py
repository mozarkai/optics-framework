"""Wait For Response on the ``chrome`` driver, from the CDP Network events the extension keeps for the run's tab."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from math import isfinite
from time import monotonic
from typing import Any

from optics_framework.common.error import Code, OpticsError
from optics_framework.common.network_capture import BODY_LIMIT, NetworkCapture
from optics_framework.common.session_liveness import raise_if_session_dead
from optics_framework.engines.drivers.cdp_responses import CdpResponses, decode_body, is_number
from optics_framework.engines.drivers.chrome_bridge.client import BridgeError
from optics_framework.engines.drivers.chrome_bridge.connect import wire_code

NEEDS_CAPTURE = "Wait For Response on the chrome driver needs capture_responses: true in its capabilities."
# The Network domain's buffers, so Chrome keeps the body of every response a wait can read.
NETWORK_BUFFERS = {"maxResourceBufferSize": BODY_LIMIT, "maxTotalBufferSize": 20 * BODY_LIMIT}
# The longest one read of the tab's events, or of one body, may take.
_READ_TIMEOUT_MS = 5_000

Rpc = Callable[..., Any]


class _OutOfTime(Exception):
    """The wait's time ran out before a body was read: its event waits for the next read."""


class _TabReader:
    """How far the run has read one tab's events, of which only a request that began after ``cutoff`` counts."""

    def __init__(self, capture: NetworkCapture, cutoff: float, next_seq: int) -> None:
        self.responses = CdpResponses(capture)
        self.responses.cutoff = cutoff
        self.next_seq = next_seq
        # Events taken from the extension that no read has yet had time for, oldest first.
        self.backlog: deque[dict[str, Any]] = deque()


class ChromeNetwork:
    """The fetch and XHR responses of the tab a chrome session last armed.

    Arming a tab keeps its debugger session open with the Network domain on, and takes Chrome's clock: from then on
    the extension keeps the tab's fetch and XHR events, and a wait counts only a request that began after the arm.
    """

    def __init__(self, rpc: Rpc) -> None:
        self._rpc = rpc
        self._capture = NetworkCapture()
        self.tab: int | None = None
        # The tabs armed since the last action began: back on one of them, the run reads on from where it was.
        self._readers: dict[int, _TabReader] = {}
        # Chrome's clock when the last action began, from the first arm since then that could take it.
        self._action_began: float | None = None
        # Why Chrome let the run read no request on a tab it armed.
        self._refusals: dict[int, str] = {}

    def action_started(self) -> None:
        """Count, on every tab, only the requests that start from now on; the next arm takes the time."""
        self._action_began = None
        self._readers.clear()
        self._capture.clear()
        self._capture.action_started()

    def arm(self, tab_id: int) -> None:
        """Count, on ``tab_id``, only the requests that start from now on."""
        try:
            armed = self._rpc("network.arm", {"tabId": tab_id, **NETWORK_BUFFERS})
        except OpticsError as error:
            raise_if_session_dead(error)
            # The action still runs on a page Chrome lets no extension debug; a wait on the tab says why it cannot read it.
            self._refuse(tab_id, str(error.__cause__ or error))
            return
        self._armed(tab_id, armed)

    def opened(self, tab_id: int, created: dict[str, Any]) -> None:
        """Take the arm that ``tabs.create`` made on the blank tab it opened, before the tab loaded its URL."""
        refusal = created.get("networkError")
        if refusal:
            self._refuse(tab_id, str(refusal))
        else:
            self._armed(tab_id, created.get("network"))

    def _armed(self, tab_id: int, armed: Any) -> None:
        cutoff = armed.get("cutoff") if isinstance(armed, dict) else None
        next_seq = armed.get("nextSeq") if isinstance(armed, dict) else None
        if not is_number(cutoff) or not isfinite(cutoff) or not isinstance(next_seq, int) or isinstance(next_seq, bool):
            self._refuse(tab_id, "the Optics Chrome Bridge extension did not say when the tab's capture began")
            return
        self._start(tab_id)
        if self._action_began is None:
            self._action_began = float(cutoff)
        self._read_from(tab_id, float(cutoff), next_seq)

    def _read_from(self, tab_id: int, cutoff: float, next_seq: int) -> None:
        self._readers[tab_id] = _TabReader(self._capture, cutoff, next_seq)
        self._capture.open_scope(tab_id)

    def forget(self, tab_id: int | None = None, back_to: int | None = None) -> None:
        """Stop reading ``tab_id``, or every tab when None: the run let go of it, and the extension let go of its capture.

        When ``tab_id`` is the tab last armed, read ``back_to`` from now on, a tab whose events the extension went on
        keeping: a request there counts from the start of the last action, since tabs share Chrome's clock."""
        if tab_id is None:
            self._readers.clear()
            self._refusals.clear()
            self._capture.clear()
            self.tab = None
            return
        refusal = self._drop(tab_id)
        if tab_id != self.tab:
            return
        self.tab = back_to
        if back_to is None or back_to in self._readers:
            return
        if self._action_began is None:
            self._refusals[back_to] = (
                "the last action ran on a tab that has closed since, and Chrome did not say when it began "
                f"({refusal or 'the tab had closed'})"
            )
        else:
            self._read_from(back_to, self._action_began, 0)

    def _drop(self, tab_id: int) -> str | None:
        """Let go of what was read on ``tab_id``, and return why Chrome let the run read nothing there, if it did not."""
        self._readers.pop(tab_id, None)
        self._capture.close_scope(tab_id)
        return self._refusals.pop(tab_id, None)

    def _refuse(self, tab_id: int, reason: str) -> None:
        self._start(tab_id)
        self._refusals[tab_id] = reason

    def _start(self, tab_id: int) -> None:
        self._drop(tab_id)
        self.tab = tab_id

    def wait(
        self, tab_id: int, url: str, method: str | None, status: int | None, timeout_s: float, began: float,
    ) -> dict[str, Any]:
        """Claim the first matching response on ``tab_id`` whose request began after the last action, in a wait that
        began at ``began``, a ``monotonic`` time."""
        # Even a zero-second wait reads the tab's events once, in the time one read may take.
        deadline = began + (timeout_s or _READ_TIMEOUT_MS / 1000)
        if tab_id in self._refusals:
            self._raise_if_closed(tab_id, deadline)
            raise OpticsError(Code.E0105, message=f"Wait For Response cannot read this tab's requests: {self._refusals[tab_id]}")
        reader = self._readers.get(tab_id)
        if reader is None:
            # No action armed the tab, so no request on it counts: the wait times out at once.
            return self._capture.wait_sync(tab_id, url, method, status, timeout_s)

        def poll() -> None:
            self._read_events(tab_id, reader, deadline)

        if not timeout_s:
            poll()
            return self._capture.wait_sync(tab_id, url, method, status, timeout_s)
        return self._capture.wait_sync(tab_id, url, method, status, timeout_s, poll=poll, deadline=deadline)

    def _raise_if_closed(self, tab_id: int, deadline: float) -> None:
        """Raise the bridge's ``no_tab`` when ``tab_id`` has closed: the run may have a tab to go on in."""
        try:
            self._take_events(tab_id, 0, deadline)
        except OpticsError as error:
            if isinstance(error.__cause__, BridgeError) and wire_code(error.__cause__) == "no_tab":
                raise

    def _take_events(self, tab_id: int, since_seq: int, deadline: float) -> Any:
        left_ms = int((deadline - monotonic()) * 1000)
        if left_ms <= 0:
            return None
        try:
            return self._rpc("network.take", {"tabId": tab_id, "sinceSeq": since_seq}, timeout_ms=min(_READ_TIMEOUT_MS, left_ms))
        except OpticsError as error:
            raise_if_session_dead(error)
            if isinstance(error.__cause__, BridgeError) and wire_code(error.__cause__) == "timeout":
                return None
            raise

    def _enqueue_events(self, reader: _TabReader, taken: Any) -> None:
        if not isinstance(taken, dict):
            return
        for event in taken.get("events") or ():
            if isinstance(event, dict) and isinstance(event.get("method"), str) and isinstance(event.get("params"), dict):
                reader.backlog.append(event)
        next_seq = taken.get("nextSeq")
        if isinstance(next_seq, int) and not isinstance(next_seq, bool):
            reader.next_seq = next_seq

    def _read_events(self, tab_id: int, reader: _TabReader, deadline: float) -> None:
        """Take the tab's new events and record them in order, until a read finds the wait's time is up: that
        event and the ones after it wait for the next read."""
        self._enqueue_events(reader, self._take_events(tab_id, reader.next_seq, deadline))
        while reader.backlog:
            event = reader.backlog[0]
            try:
                reader.responses.event(tab_id, event["method"], event["params"], lambda request_id: self._read_body(tab_id, request_id, deadline))
            except _OutOfTime:
                return
            reader.backlog.popleft()

    def _read_body(self, tab_id: int, request_id: str, deadline: float) -> bytes | None:
        left_ms = int((deadline - monotonic()) * 1000)
        if left_ms <= 0:
            raise _OutOfTime
        try:
            body = self._rpc("network.body", {"tabId": tab_id, "requestId": request_id}, timeout_ms=min(_READ_TIMEOUT_MS, left_ms))
        except OpticsError as error:
            raise_if_session_dead(error)
            if monotonic() >= deadline:
                raise _OutOfTime from error
            # Chrome evicts old bodies and does not keep every response.
            return None
        return decode_body(body)
