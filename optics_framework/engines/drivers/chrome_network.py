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


class ChromeNetwork:
    """The fetch and XHR responses of the tab a chrome session last armed.

    Arming a tab keeps its debugger session open with the Network domain on, and takes Chrome's clock: from then on
    the extension keeps the tab's fetch and XHR events, and a wait counts only a request that began after the arm.
    """

    def __init__(self, rpc: Rpc) -> None:
        self._rpc = rpc
        self._capture = NetworkCapture()
        self._responses = CdpResponses(self._capture)
        self.tab: int | None = None
        self._next_seq = 0
        # Events taken from the extension that no read has yet had time for, oldest first.
        self._backlog: deque[dict[str, Any]] = deque()
        self._refusal: str | None = None
        self._bodies: dict[str, bytes | None] = {}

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
        self._responses.cutoff = float(cutoff)
        self._next_seq = next_seq
        self._capture.open_scope(tab_id)

    def forget(self, tab_id: int | None = None) -> None:
        """Stop reading ``tab_id``, or the armed tab when None: the run let go of it, and the extension let go of its capture."""
        if tab_id is None or tab_id == self.tab:
            self._responses.clear()
            self._backlog.clear()
            self._bodies.clear()
            self._capture.clear()
            self.tab = None
            self._refusal = None

    def _refuse(self, tab_id: int, reason: str) -> None:
        self._start(tab_id)
        self._refusal = reason

    def _start(self, tab_id: int) -> None:
        self._responses.clear()
        self._backlog.clear()
        self._bodies.clear()
        self._capture.clear()
        self._capture.action_started()
        self.tab = tab_id
        self._refusal = None

    def wait(self, tab_id: int, url: str, method: str | None, status: int | None, timeout_s: float) -> dict[str, Any]:
        """Claim the first matching response on ``tab_id`` whose request began after the tab was last armed."""
        if tab_id == self.tab and self._refusal is not None:
            raise OpticsError(Code.E0105, message=f"Wait For Response cannot read this tab's requests: {self._refusal}")
        if tab_id != self.tab:
            # No action armed the tab, so no request on it counts: the wait times out at once.
            return self._capture.wait_sync(tab_id, url, method, status, timeout_s)
        # Even a zero-second wait reads the tab's events once, in the time one read may take.
        deadline = monotonic() + (timeout_s or _READ_TIMEOUT_MS / 1000)

        def poll() -> bool:
            return self._read_events(tab_id, deadline)

        return self._capture.wait_sync(tab_id, url, method, status, timeout_s, poll=poll, deadline=deadline)

    def _take_events(self, tab_id: int, deadline: float) -> Any:
        left_ms = int((deadline - monotonic()) * 1000)
        if left_ms <= 0:
            return None
        try:
            return self._rpc("network.take", {"tabId": tab_id, "sinceSeq": self._next_seq}, timeout_ms=min(_READ_TIMEOUT_MS, left_ms))
        except OpticsError as error:
            raise_if_session_dead(error)
            if isinstance(error.__cause__, BridgeError) and wire_code(error.__cause__) == "timeout":
                return None
            raise

    def _enqueue_events(self, taken: Any) -> None:
        if not isinstance(taken, dict):
            return
        for event in taken.get("events") or ():
            if isinstance(event, dict) and isinstance(event.get("method"), str) and isinstance(event.get("params"), dict):
                self._backlog.append(event)
        next_seq = taken.get("nextSeq")
        if isinstance(next_seq, int) and not isinstance(next_seq, bool):
            self._next_seq = next_seq

    def _drain_backlog(self, tab_id: int, deadline: float) -> bool:
        while self._backlog:
            event = self._backlog[0]
            params = event["params"]
            request_id = params.get("requestId")
            embedded = event["method"] == "Network.loadingFinished" and isinstance(request_id, str) and "body" in params
            if embedded:
                self._bodies[request_id] = decode_body(params)
            try:
                self._responses.event(
                    tab_id, event["method"], params, lambda rid: self._read_body(tab_id, rid, deadline)
                )
            except _OutOfTime:
                return False
            finally:
                if embedded:
                    self._bodies.pop(request_id, None)
            self._backlog.popleft()
        return True

    def _read_events(self, tab_id: int, deadline: float) -> bool:
        """Drain the tab's ready event batches in order. Returns whether a later event is still pending at the
        extension, so a zero-second wait can finish its body within the read deadline."""
        pending = False
        while True:
            taken = self._take_events(tab_id, deadline)
            if taken is None:
                return pending
            self._enqueue_events(taken)
            if not self._drain_backlog(tab_id, deadline) or not isinstance(taken, dict):
                return pending
            pending = bool(taken.get("pending"))
            if pending or not bool(taken.get("more")):
                return pending
            if monotonic() >= deadline:
                return True

    def _read_body(self, tab_id: int, request_id: str, deadline: float) -> bytes | None:
        if request_id in self._bodies:
            return self._bodies.pop(request_id)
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
