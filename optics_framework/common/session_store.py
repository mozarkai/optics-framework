"""What a session is when no process holds it: its state, and the store that keeps that state (#351).

A live ``Session`` holds a driver connection, a temp folder and asyncio objects that only exist in one
process. ``SessionState`` is the part that can be written down, so that another worker or a restarted
server can rebuild the live session from it.
"""
import base64
import json
import os
import re
import tempfile
import threading
import time
import uuid
from abc import ABC, abstractmethod
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from optics_framework.common.config_handler import Config
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.logging_config import internal_logger
from optics_framework.common.models import ApiData, ElementData, ErrorDefinitions, ModuleData, TemplateData

STORE_ENV = "OPTICS_SESSION_STORE"
# A turn renews its lease while it runs (SessionManager._turn), so this is how long a session
# stays held after its holder died, not how long a step may take.
DEFAULT_LEASE_S = 60.0
# A session start that never settled (its worker died) gives its place back after this long.
ADMIT_TTL_S = 600.0
_SESSION_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")


class SessionOwnedElsewhere(Exception):
    """This instance cannot serve the session now: another one holds it, or its driver cannot move."""


class SessionEnded(SessionOwnedElsewhere):
    """The session ended while this instance waited for it."""


class SessionStatus(str, Enum):
    CREATING = "creating"
    ACTIVE = "active"


class DriverBinding(BaseModel):
    """Where a session's driver lives, and what another instance needs to reach it."""
    driver_type: str
    migratable: bool = False
    reattach: dict[str, Any] = Field(default_factory=dict)
    # The driver holds something only its instance has (a download not collected yet): until then,
    # or until ``pinned_until`` (epoch seconds) passes, only that instance serves the session.
    pinned_to: str | None = None
    pinned_until: float = 0.0

    def pinned_elsewhere(self, instance_id: str) -> bool:
        return self.pinned_to not in (None, instance_id) and self.pinned_until > time.time()


class SessionState(BaseModel):
    """The part of a session that can be stored and rebuilt from.

    Not its test cases: a session that runs a suite stays with the instance that started it
    (``session_manager._binding``), so only sessions driven step by step are rebuilt.
    """
    session_id: str
    config: Config
    modules: ModuleData | None = None
    elements: ElementData | None = None
    secrets: list[str] = Field(default_factory=list)
    apis: ApiData | None = None
    templates: TemplateData | None = None
    error_definitions: ErrorDefinitions | None = None
    # name -> base64 of the image: a temp path would mean nothing to another instance.
    inline_templates: dict[str, str] = Field(default_factory=dict)
    driver_binding: DriverBinding | None = None
    caller: str | None = None   # the API-token caller that owns it, enforced on any worker (#314)
    status: SessionStatus = SessionStatus.CREATING
    owner_instance_id: str | None = None
    version: int = 0
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


def encode_template(path: str) -> str:
    return base64.b64encode(Path(path).read_bytes()).decode("ascii")


class SessionStore(ABC):
    """Keeps session states by id, and says which instance may use a session right now.

    A lease is one acquisition: ``acquire_lease`` answers a token, and only that token renews or
    releases it, so an instance that lost its lease cannot touch the one that replaced it.
    """

    @abstractmethod
    def put_state(self, state: SessionState, lease: str | None = None) -> bool:
        """Store the state. With ``lease``, only while that lease still holds the session; False if it does not."""

    @abstractmethod
    def get_state(self, session_id: str) -> SessionState | None:
        pass

    @abstractmethod
    def delete_state(self, session_id: str) -> None:
        pass

    @abstractmethod
    def list_states(self) -> list[SessionState]:
        pass

    @abstractmethod
    def acquire_lease(self, session_id: str, instance_id: str, ttl_s: float = DEFAULT_LEASE_S) -> str | None:
        """Take the session for ``instance_id``: the lease's token, or None while another lease is live."""

    @abstractmethod
    def renew_lease(self, session_id: str, lease: str, ttl_s: float = DEFAULT_LEASE_S) -> bool:
        """Keep the lease for another ``ttl_s``; False if it no longer holds the session."""

    @abstractmethod
    def release_lease(self, session_id: str, lease: str) -> None:
        pass

    @abstractmethod
    def admit(self, caller: str | None, limit: int | None, ttl_s: float = ADMIT_TTL_S) -> tuple[str | None, int]:
        """Reserve a place for a session ``caller`` is starting, on every instance at once.

        Answers the reservation and how many sessions the caller runs or starts; no reservation
        when that already is ``limit``.
        """

    @abstractmethod
    def settle(self, reservation: str) -> None:
        """Give a reservation back: its session's state is stored, or its start failed."""

    @abstractmethod
    def add_event(self, session_id: str, event: dict[str, Any]) -> None:
        """Queue an execution event of the session for whichever instance streams them."""

    @abstractmethod
    def take_events(self, session_id: str) -> list[dict[str, Any]]:
        """The session's queued events, oldest first; each event is handed out once."""


def _running(states: list[SessionState], caller: str | None) -> int:
    return sum(1 for state in states if state.caller == caller)


class InMemorySessionStore(SessionStore):
    """States in one process's memory: for tests, and for callers that share one store object."""

    def __init__(self) -> None:
        self._states: dict[str, str] = {}
        self._leases: dict[str, tuple[str, float]] = {}
        self._claims: dict[str, tuple[str | None, float]] = {}
        self._events: dict[str, list[dict[str, Any]]] = {}
        # Managers on several threads share one store: a check and the write it leads to are one step.
        self._lock = threading.Lock()

    def _held(self, session_id: str, lease: str) -> bool:
        held = self._leases.get(session_id)
        return held is not None and held[0] == lease

    def put_state(self, state: SessionState, lease: str | None = None) -> bool:
        with self._lock:
            if lease is not None and not self._held(state.session_id, lease):
                return False
            self._states[state.session_id] = state.model_dump_json()
            return True

    def get_state(self, session_id: str) -> SessionState | None:
        raw = self._states.get(session_id)
        return SessionState.model_validate_json(raw) if raw is not None else None

    def delete_state(self, session_id: str) -> None:
        with self._lock:
            self._states.pop(session_id, None)
            self._leases.pop(session_id, None)
            self._events.pop(session_id, None)

    def list_states(self) -> list[SessionState]:
        with self._lock:
            stored = tuple(self._states.values())
        return [SessionState.model_validate_json(raw) for raw in stored]

    def acquire_lease(self, session_id: str, instance_id: str, ttl_s: float = DEFAULT_LEASE_S) -> str | None:
        with self._lock:
            held = self._leases.get(session_id)
            if held is not None and held[1] > time.monotonic():
                return None
            lease = f"{instance_id}:{uuid.uuid4().hex}"
            self._leases[session_id] = (lease, time.monotonic() + ttl_s)
            return lease

    def renew_lease(self, session_id: str, lease: str, ttl_s: float = DEFAULT_LEASE_S) -> bool:
        with self._lock:
            if not self._held(session_id, lease):
                return False
            self._leases[session_id] = (lease, time.monotonic() + ttl_s)
            return True

    def release_lease(self, session_id: str, lease: str) -> None:
        with self._lock:
            if self._held(session_id, lease):
                del self._leases[session_id]

    def admit(self, caller: str | None, limit: int | None, ttl_s: float = ADMIT_TTL_S) -> tuple[str | None, int]:
        with self._lock:
            now = time.monotonic()
            self._claims = {claim: held for claim, held in self._claims.items() if held[1] > now}
            states = [SessionState.model_validate_json(raw) for raw in self._states.values()]
            running = _running(states, caller) + sum(1 for held in self._claims.values() if held[0] == caller)
            if limit is not None and running >= limit:
                return None, running
            reservation = uuid.uuid4().hex
            self._claims[reservation] = (caller, now + ttl_s)
            return reservation, running

    def settle(self, reservation: str) -> None:
        with self._lock:
            self._claims.pop(reservation, None)

    def add_event(self, session_id: str, event: dict[str, Any]) -> None:
        with self._lock:
            self._events.setdefault(session_id, []).append(event)

    def take_events(self, session_id: str) -> list[dict[str, Any]]:
        with self._lock:
            return self._events.pop(session_id, [])


@contextmanager
def _file_lock(path: Path) -> Iterator[None]:
    """Hold ``path`` against every other process and thread that locks it."""
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        if os.name == "nt":
            import msvcrt  # noqa: PLC0415  Windows only
            while True:
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    time.sleep(0.005)  # held by another process for the length of one small write
            try:
                yield
            finally:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl  # noqa: PLC0415  not on Windows
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield  # closing the file below gives the lock back
    finally:
        os.close(fd)


class FileSessionStore(SessionStore):
    """States as files in one folder, for the workers of one host or hosts that share the folder.

    A state holds the session's configuration, which can name credentials, so the files are
    readable by their owner only and a folder other users can write to is refused.
    """

    def __init__(self, folder: str) -> None:
        self._folder = Path(folder).expanduser()
        self._folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        if os.name != "nt" and self._folder.stat().st_mode & 0o022:
            # mkdir leaves a folder that was already there as it is, and whoever can write here can
            # replace a session's state or take its lease.
            raise OpticsError(
                Code.E0501,
                f"The session store folder {self._folder} can be changed by other users. "
                f"Make it private (chmod 700 {self._folder}) or name another folder in {STORE_ENV}.",
            )
        self._mutex = threading.Lock()

    @contextmanager
    def _locked(self) -> Iterator[None]:
        """One lease, reservation or event change at a time, across the instances that share the folder."""
        with self._mutex, _file_lock(self._folder / ".lock"):
            yield

    def _path(self, session_id: str, suffix: str) -> Path:
        # The id arrives in a URL: only a plain name may become a file name.
        if not _SESSION_ID.fullmatch(session_id):
            raise ValueError("not a session id")
        return self._folder / f"{session_id}{suffix}"

    def _write(self, path: Path, text: str) -> None:
        """Replace the file in one move, so a reader sees the old text or the new, never a part."""
        fd, tmp = tempfile.mkstemp(dir=self._folder, prefix=".new-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(text)
            for attempt in range(20):
                try:
                    os.replace(tmp, path)
                    return
                except PermissionError:
                    # Windows refuses while another process reads the file.
                    if attempt == 19:
                        raise
                    time.sleep(0.01)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    @staticmethod
    def _remove(path: Path) -> None:
        for attempt in range(20):
            try:
                path.unlink(missing_ok=True)
                return
            except PermissionError:
                # Windows again: another process has the file open for a moment.
                if attempt == 19:
                    raise
                time.sleep(0.01)

    def put_state(self, state: SessionState, lease: str | None = None) -> bool:
        path = self._path(state.session_id, ".json")
        if lease is None:
            self._write(path, state.model_dump_json())
            return True
        with self._locked():
            if not self._held(state.session_id, lease):
                return False
            self._write(path, state.model_dump_json())
            return True

    def get_state(self, session_id: str) -> SessionState | None:
        try:
            raw = self._path(session_id, ".json").read_text(encoding="utf-8")
        except (FileNotFoundError, ValueError):
            return None
        return SessionState.model_validate_json(raw)

    def delete_state(self, session_id: str) -> None:
        with self._locked():
            for suffix in (".json", ".lease", ".events"):
                self._remove(self._path(session_id, suffix))

    def list_states(self) -> list[SessionState]:
        states = []
        for path in sorted(self._folder.glob("*.json")):
            try:
                states.append(SessionState.model_validate_json(path.read_text(encoding="utf-8")))
            except (OSError, ValueError) as e:
                internal_logger.warning("Skipping the session state %s: %s", path.name, e)
        return states

    @staticmethod
    def _read(path: Path) -> dict | None:
        try:
            held = json.loads(path.read_text(encoding="utf-8"))
            return held if isinstance(held, dict) and "expires" in held else None
        except (OSError, ValueError):
            return None

    def _held(self, session_id: str, lease: str) -> bool:
        held = self._read(self._path(session_id, ".lease"))
        return held is not None and held.get("token") == lease

    def _live(self, path: Path, ttl_s: float) -> bool:
        held = self._read(path)
        if held is not None:
            return float(held["expires"]) > time.time()
        # Not a lease this store wrote: live until it is older than a lease lasts.
        try:
            return time.time() - path.stat().st_mtime < ttl_s
        except OSError:
            return False

    def _write_lease(self, path: Path, instance_id: str, lease: str, ttl_s: float) -> None:
        self._write(path, json.dumps({"owner": instance_id, "token": lease, "expires": time.time() + ttl_s}))

    def acquire_lease(self, session_id: str, instance_id: str, ttl_s: float = DEFAULT_LEASE_S) -> str | None:
        path = self._path(session_id, ".lease")
        with self._locked():
            if path.exists() and self._live(path, ttl_s):
                return None
            # Free, or its holder died. A lease is written whole or not at all, so a failed
            # write leaves the session as free as it was.
            lease = uuid.uuid4().hex
            self._write_lease(path, instance_id, lease, ttl_s)
            return lease

    def renew_lease(self, session_id: str, lease: str, ttl_s: float = DEFAULT_LEASE_S) -> bool:
        path = self._path(session_id, ".lease")
        with self._locked():
            held = self._read(path)
            if held is None or held.get("token") != lease:
                return False
            self._write_lease(path, str(held.get("owner", "")), lease, ttl_s)
            return True

    def release_lease(self, session_id: str, lease: str) -> None:
        path = self._path(session_id, ".lease")
        with self._locked():
            if self._held(session_id, lease):
                self._remove(path)

    def admit(self, caller: str | None, limit: int | None, ttl_s: float = ADMIT_TTL_S) -> tuple[str | None, int]:
        with self._locked():
            starting = 0
            for path in self._folder.glob("*.claim"):
                claim = self._read(path)
                if claim is None or float(claim["expires"]) <= time.time():
                    self._remove(path)
                elif claim.get("caller") == caller:
                    starting += 1
            running = _running(self.list_states(), caller) + starting
            if limit is not None and running >= limit:
                return None, running
            reservation = uuid.uuid4().hex
            self._write(self._folder / f"{reservation}.claim", json.dumps({"caller": caller, "expires": time.time() + ttl_s}))
            return reservation, running

    def settle(self, reservation: str) -> None:
        with self._locked():
            self._remove(self._path(reservation, ".claim"))

    def add_event(self, session_id: str, event: dict[str, Any]) -> None:
        path = self._path(session_id, ".events")
        with self._locked():
            fd = os.open(path, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as f:
                f.write(json.dumps(event) + "\n")

    def take_events(self, session_id: str) -> list[dict[str, Any]]:
        path = self._path(session_id, ".events")
        with self._locked():
            try:
                lines = path.read_text(encoding="utf-8").splitlines()
            except OSError:
                return []
            self._remove(path)
        events = []
        for line in lines:
            try:
                events.append(json.loads(line))
            except ValueError:
                internal_logger.warning("Skipping an event of session %s that cannot be read", session_id)
        return events


def store_from_env() -> SessionStore | None:
    """The store ``OPTICS_SESSION_STORE`` names (a folder), or None: sessions then stay in this process."""
    folder = os.environ.get(STORE_ENV, "").strip()
    return FileSessionStore(folder) if folder else None
