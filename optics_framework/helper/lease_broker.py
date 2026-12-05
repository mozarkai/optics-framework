"""Decide when each pool device may start and close sessions left open by its worker.

A device of an entry that names its device starts at once, as before. A leased device waits until its provider has a
device free according to the latest plan snapshot. Jobs outside the pool can still compete for that slot. Devices of one
provider start one at a time, ``ramp_s`` apart; while none is free, the broker asks again after a random pause that
doubles each time (full jitter), so devices that wait together do not ask together. A device that waits longer than
its entry's ``lease.wait_s`` is refused with E0107.

The pool's process ends every session a device reported when the device's process ends, however it ended: a process
that was killed, or that crashed, cannot end its own, and a cloud bills a session it leaves open until its idle limit.
"""
import random
import threading
import time
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Optional

from optics_framework.common.config_handler import Config
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.logging_config import internal_logger
from optics_framework.helper.leases import Busy, Provider, provider_for

_BACKOFF_BASE_S = 2.0
_BACKOFF_CAP_S = 30.0
_FINISH_WAIT_S = 30.0


class State(StrEnum):
    WAITING = "waiting"
    STARTED = "started"
    ENDED = "ended"
    REFUSED = "refused"


@dataclass
class _Lease:
    device: str
    entry: str
    # When the provider first said no device was free while this lease waited: its lease.wait_s counts from here,
    # so its turn in the start ramp does not use the wait up.
    refused_at: Optional[float] = None
    state: State = State.WAITING
    sessions: list[str] = field(default_factory=list)


@dataclass
class _Account:
    """Entries whose devices count against one plan: they start in turn, and wait for a free device together."""
    next_ask: float = 0.0
    tries: int = 0
    # Why the last count of free devices could not be read, as a plan API that failed; None once one is read.
    unavailable: Optional[str] = None
    polling: bool = False
    poll_result: Optional[tuple[str, float | OpticsError, Optional[str]]] = None


@dataclass
class _Entry:
    provider: Provider
    wait_s: float
    account: _Account


class Broker:
    def __init__(self, config: Config, entries: dict[str, str], run: str):
        """``entries`` maps each device of the run, in its order, to the entry of the devices block it comes from."""
        self.run = run
        self.entries: dict[str, _Entry] = {}
        accounts: dict[object, _Account] = {}
        for entry in dict.fromkeys(entries.values()):
            own = config.devices[entry]
            provider = provider_for(own)
            account = accounts.setdefault(provider.account(), _Account())
            self.entries[entry] = _Entry(provider, own.lease.wait_s if own.lease else 0.0, account)
        self.leases = {device: _Lease(device, entry) for device, entry in entries.items()}
        self._releases: list[tuple[threading.Thread, list[str]]] = []
        self._notes: dict[str, str] = {}
        self._lock = threading.Lock()

    def check(self) -> dict[str, OpticsError]:
        """Refuse each device of an entry that no wait lets start: a selector no device matches, refused credentials."""
        refused: dict[str, OpticsError] = {}
        for name, entry in self.entries.items():
            try:
                entry.provider.check()
            except OpticsError as error:
                refused.update(self._refuse(name, error))
        return refused

    def due(self) -> tuple[list[tuple[str, Optional[dict[str, Any]]]], dict[str, OpticsError]]:
        """The devices that start now, each with the capabilities its provider granted (None: the entry's own), and
        the devices refused while they waited. Remote provider polls run off the pool loop so slow HTTP never stalls
        events or meetings."""
        starting: list[tuple[str, Optional[dict[str, Any]]]] = []
        refused: dict[str, OpticsError] = {}
        now = time.monotonic()
        for name, entry in self.entries.items():
            waiting = self._of(name, State.WAITING)
            if not waiting:
                self._drop_stale_poll(entry.account, name)
                continue
            account = entry.account
            self._expire(name, entry, waiting, now, refused)
            waiting = [lease for lease in waiting if lease.state is State.WAITING]
            if not waiting:
                self._drop_stale_poll(account, name)
                continue
            if entry.provider.name == "static":
                self._apply_free(name, entry, waiting, entry.provider.free(0, 0), None, now, starting, refused)
                continue
            outcome = self._take_poll(account, name)
            if outcome is not None:
                result, unavailable = outcome
                self._apply_free(name, entry, waiting, result, unavailable, now, starting, refused)
            elif now >= account.next_ask:
                self._start_poll(name, entry)
        return starting, refused

    def _drop_stale_poll(self, account: _Account, name: str) -> None:
        with self._lock:
            if account.poll_result is not None and account.poll_result[0] == name:
                account.poll_result = None

    def _take_poll(self, account: _Account, name: str) -> Optional[tuple[float | OpticsError, Optional[str]]]:
        with self._lock:
            if account.poll_result is not None and account.poll_result[0] == name:
                _, result, unavailable = account.poll_result
                account.poll_result = None
                return result, unavailable
        return None

    def _start_poll(self, name: str, entry: _Entry) -> None:
        account = entry.account
        with self._lock:
            if account.polling or account.poll_result is not None:
                return
            account.polling = True
        active = self._active(account)
        active_count, pending_count = len(active), sum(not lease.sessions for lease in active)

        def poll() -> None:
            result: float | OpticsError = 0.0
            unavailable: Optional[str] = None
            try:
                result = entry.provider.free(active_count, pending_count)
                unavailable = entry.provider.unavailable
            except OpticsError as error:
                result = error
            except Exception as error:  # NOSONAR - provider HTTP/SDK errors must not stall future polls
                internal_logger.warning("Lease poll for %s failed: %s", name, error)
                unavailable = str(error) or type(error).__name__
            finally:
                with self._lock:
                    account.poll_result = (name, result, unavailable)
                    account.polling = False

        threading.Thread(target=poll, name=f"optics lease poll {name}", daemon=True).start()

    def _apply_free(
        self,
        name: str,
        entry: _Entry,
        waiting: list[_Lease],
        result: float | OpticsError,
        unavailable: Optional[str],
        now: float,
        starting: list[tuple[str, Optional[dict[str, Any]]]],
        refused: dict[str, OpticsError],
    ) -> None:
        if isinstance(result, OpticsError):
            refused.update(self._refuse(name, result))
            return
        account = entry.account
        account.unavailable = unavailable
        if result >= 1:
            starting.extend(self._grant(entry, waiting, result))
            account.tries, account.next_ask = 0, now + entry.provider.ramp_s
        else:
            self._none_free(account, now)

    def _none_free(self, account: _Account, now: float) -> None:
        """No device is free: each waiting lease on this account starts waiting now if it had not, and the account
        asks again after a random pause that doubles each time (full jitter)."""
        for lease in self.leases.values():
            if lease.state is State.WAITING and self.entries[lease.entry].account is account and lease.refused_at is None:
                lease.refused_at = now
        account.tries += 1
        account.next_ask = now + random.random() * min(_BACKOFF_CAP_S, _BACKOFF_BASE_S * 2 ** min(account.tries, 4))  # nosec B311 - backoff jitter, not crypto

    def _grant(self, entry: _Entry, waiting: list[_Lease], free: float) -> list[tuple[str, Optional[dict[str, Any]]]]:
        count = int(min(free, 1 if entry.provider.ramp_s else len(waiting)))
        granted = []
        for lease in waiting[:count]:
            lease.state = State.STARTED
            granted.append((lease.device, entry.provider.grant(lease.device, self.run)))
        return granted

    @staticmethod
    def _expire(name: str, entry: _Entry, waiting: list[_Lease], now: float,
                refused: dict[str, OpticsError]) -> None:
        # Only a capacity refusal counts toward the deadline. Pacing alone doesn't consume the wait.
        for lease in waiting:
            if lease.refused_at is not None and now - lease.refused_at >= entry.wait_s:
                lease.state = State.REFUSED
                failure = entry.account.unavailable
                refused[lease.device] = OpticsError(Code.E0102, message=(
                    f"{entry.provider.name} did not say how many devices are free for {entry.wait_s:g} s (lease.wait_s):"
                    f" {failure}.")) if failure else Busy(
                    f"No device of {name} came free at {entry.provider.name} in {entry.wait_s:g} s (lease.wait_s).")

    def waiting(self) -> bool:
        return any(lease.state is State.WAITING for lease in self.leases.values())

    def waiting_names(self) -> set[str]:
        return {lease.device for lease in self.leases.values() if lease.state is State.WAITING}

    def blocked(self) -> bool:
        return any(
            lease.state is State.REFUSED or (lease.state is State.WAITING and lease.refused_at is not None)
            for lease in self.leases.values()
        )

    def pause(self) -> None:
        """Clear capacity wait timestamps while the pool has no queued cases to hand to a waiting lease."""
        for lease in self.leases.values():
            if lease.state is State.WAITING:
                lease.refused_at = None

    def cancel(self) -> list[str]:
        """Start no device that still waits: the run stops, or has no work left for it."""
        cancelled = [lease.device for lease in self.leases.values() if lease.state is State.WAITING]
        for device in cancelled:
            self.leases[device].state = State.ENDED
        return cancelled

    def opened(self, device: str, session_id: str) -> None:
        self.leases[device].sessions.append(session_id)

    def ended(self, device: str) -> None:
        """The device's process ended: end what it left open, and learn what its provider gave it, without holding
        the pool up."""
        lease = self.leases[device]
        lease.state = State.ENDED
        if not lease.sessions:
            return
        sessions = list(lease.sessions)
        thread = threading.Thread(target=self._release, args=(lease, sessions), name=f"optics release {device}",
                                  daemon=True)
        self._releases.append((thread, sessions))
        thread.start()

    def finish(self) -> dict[str, str]:
        """Wait for the ends of the sessions, a bounded time, and give what each device's provider said it gave it."""
        deadline = time.monotonic() + _FINISH_WAIT_S
        for thread, sessions in self._releases:
            thread.join(timeout=max(0.0, deadline - time.monotonic()))
            if thread.is_alive():
                internal_logger.warning(
                    "%s did not finish within %.0fs; sessions still closing: %s",
                    thread.name, _FINISH_WAIT_S, ", ".join(sessions),
                )
        with self._lock:
            return dict(self._notes)

    def _release(self, lease: _Lease, sessions: list[str]) -> None:
        provider = self.entries[lease.entry].provider
        for session_id in sessions:
            try:
                provider.release(session_id)
                note = provider.describe(session_id)
            except Exception as error:  # NOSONAR - a provider's HTTP client raises its own errors; the run's report goes on
                internal_logger.warning("Could not end session %s of %s: %s", session_id, lease.device, error)
                continue
            if note:
                with self._lock:
                    self._notes[lease.device] = "; ".join(filter(None, (self._notes.get(lease.device), note)))

    def _active(self, account: _Account) -> list[_Lease]:
        return [lease for lease in self.leases.values()
                if lease.state is State.STARTED and self.entries[lease.entry].account is account]

    def _of(self, entry: str, state: State) -> list[_Lease]:
        return [lease for lease in self.leases.values() if lease.entry == entry and lease.state is state]

    def _refuse(self, entry: str, error: OpticsError) -> dict[str, OpticsError]:
        refused = self._of(entry, State.WAITING)
        for lease in refused:
            lease.state = State.REFUSED
        return {lease.device: error for lease in refused}
