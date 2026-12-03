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
import time
import uuid
from abc import ABC, abstractmethod
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field

from optics_framework.common.config_handler import Config
from optics_framework.common.logging_config import internal_logger
from optics_framework.common.models import ApiData, ElementData, ModuleData, TemplateData

STORE_ENV = "OPTICS_SESSION_STORE"
DEFAULT_LEASE_S = 600.0
_SESSION_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")


class SessionOwnedElsewhere(Exception):
    """This instance cannot serve the session now: another one holds it, or its driver cannot move."""


class SessionStatus(str, Enum):
    CREATING = "creating"
    ACTIVE = "active"


class DriverBinding(BaseModel):
    """Where a session's driver lives, and what another instance needs to reach it."""
    driver_type: str
    migratable: bool = False
    reattach: Dict[str, Any] = Field(default_factory=dict)


class SessionState(BaseModel):
    """The part of a session that can be stored and rebuilt from."""
    session_id: str
    config: Config
    modules: Optional[ModuleData] = None
    elements: Optional[ElementData] = None
    secrets: List[str] = Field(default_factory=list)
    apis: Optional[ApiData] = None
    templates: Optional[TemplateData] = None
    # name -> base64 of the image: a temp path would mean nothing to another instance.
    inline_templates: Dict[str, str] = Field(default_factory=dict)
    driver_binding: Optional[DriverBinding] = None
    caller: Optional[str] = None   # the API-token caller that owns it, enforced on any worker (#314)
    status: SessionStatus = SessionStatus.CREATING
    owner_instance_id: Optional[str] = None
    version: int = 0
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


def encode_template(path: str) -> str:
    return base64.b64encode(Path(path).read_bytes()).decode("ascii")


class SessionStore(ABC):
    """Keeps session states by id, and says which instance may use a session right now."""

    @abstractmethod
    def put_state(self, state: SessionState) -> None:
        pass

    @abstractmethod
    def get_state(self, session_id: str) -> Optional[SessionState]:
        pass

    @abstractmethod
    def delete_state(self, session_id: str) -> None:
        pass

    @abstractmethod
    def list_states(self) -> List[SessionState]:
        pass

    @abstractmethod
    def acquire_lease(self, session_id: str, instance_id: str, ttl_s: float = DEFAULT_LEASE_S) -> bool:
        """Take the session for ``instance_id``; False while another holder's lease is live."""

    @abstractmethod
    def renew_lease(self, session_id: str, instance_id: str, ttl_s: float = DEFAULT_LEASE_S) -> None:
        pass

    @abstractmethod
    def release_lease(self, session_id: str, instance_id: str) -> None:
        pass


class InMemorySessionStore(SessionStore):
    """States in one process's memory: for tests, and for callers that share one store object."""

    def __init__(self) -> None:
        self._states: Dict[str, str] = {}
        self._leases: Dict[str, tuple[str, float]] = {}

    def put_state(self, state: SessionState) -> None:
        self._states[state.session_id] = state.model_dump_json()

    def get_state(self, session_id: str) -> Optional[SessionState]:
        raw = self._states.get(session_id)
        return SessionState.model_validate_json(raw) if raw is not None else None

    def delete_state(self, session_id: str) -> None:
        self._states.pop(session_id, None)
        self._leases.pop(session_id, None)

    def list_states(self) -> List[SessionState]:
        return [SessionState.model_validate_json(raw) for raw in self._states.values()]

    def acquire_lease(self, session_id: str, instance_id: str, ttl_s: float = DEFAULT_LEASE_S) -> bool:
        held = self._leases.get(session_id)
        if held is not None and held[1] > time.monotonic():
            return False
        self._leases[session_id] = (instance_id, time.monotonic() + ttl_s)
        return True

    def renew_lease(self, session_id: str, instance_id: str, ttl_s: float = DEFAULT_LEASE_S) -> None:
        held = self._leases.get(session_id)
        if held is not None and held[0] == instance_id:
            self._leases[session_id] = (instance_id, time.monotonic() + ttl_s)

    def release_lease(self, session_id: str, instance_id: str) -> None:
        held = self._leases.get(session_id)
        if held is not None and held[0] == instance_id:
            del self._leases[session_id]


class FileSessionStore(SessionStore):
    """States as files in one folder, for the workers of one host or hosts that share the folder.

    A state holds the session's configuration, which can name credentials, so the folder and
    its files are readable by their owner only.
    """

    def __init__(self, folder: str) -> None:
        self._folder = Path(folder).expanduser()
        self._folder.mkdir(parents=True, exist_ok=True, mode=0o700)

    def _path(self, session_id: str, suffix: str) -> Path:
        # The id arrives in a URL: only a plain name may become a file name.
        if not _SESSION_ID.fullmatch(session_id):
            raise ValueError("not a session id")
        return self._folder / f"{session_id}{suffix}"

    def put_state(self, state: SessionState) -> None:
        path = self._path(state.session_id, ".json")
        fd, tmp = tempfile.mkstemp(dir=self._folder, prefix=".state-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(state.model_dump_json())
            os.replace(tmp, path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    def get_state(self, session_id: str) -> Optional[SessionState]:
        try:
            raw = self._path(session_id, ".json").read_text(encoding="utf-8")
        except (FileNotFoundError, ValueError):
            return None
        return SessionState.model_validate_json(raw)

    def delete_state(self, session_id: str) -> None:
        for suffix in (".json", ".lease"):
            self._path(session_id, suffix).unlink(missing_ok=True)

    def list_states(self) -> List[SessionState]:
        states = []
        for path in sorted(self._folder.glob("*.json")):
            try:
                states.append(SessionState.model_validate_json(path.read_text(encoding="utf-8")))
            except (OSError, ValueError) as e:
                internal_logger.warning("Skipping the session state %s: %s", path.name, e)
        return states

    @staticmethod
    def _lease_body(instance_id: str, ttl_s: float) -> str:
        return json.dumps({"owner": instance_id, "expires": time.time() + ttl_s})

    @staticmethod
    def _read_lease(path: Path) -> Optional[dict]:
        try:
            held = json.loads(path.read_text(encoding="utf-8"))
            return held if isinstance(held, dict) and "owner" in held and "expires" in held else None
        except (OSError, ValueError):
            return None

    def _live(self, path: Path, ttl_s: float) -> bool:
        held = self._read_lease(path)
        if held is not None:
            return float(held["expires"]) > time.time()
        # Being written right now, or left broken by a crash: live until it is older than a lease lasts.
        try:
            return time.time() - path.stat().st_mtime < ttl_s
        except OSError:
            return False

    def acquire_lease(self, session_id: str, instance_id: str, ttl_s: float = DEFAULT_LEASE_S) -> bool:
        path = self._path(session_id, ".lease")
        for _ in range(2):
            try:
                fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                if self._live(path, ttl_s):
                    return False
                # Its holder died. Move it aside, so that two instances cannot both clear it and both win.
                aside = path.with_name(f".{path.name}.{uuid.uuid4().hex}")
                try:
                    os.rename(path, aside)
                except OSError:
                    return False
                if self._live(aside, ttl_s):
                    # Another instance took the session in between: give its lease back.
                    os.rename(aside, path)
                    return False
                aside.unlink(missing_ok=True)
                continue
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(self._lease_body(instance_id, ttl_s))
            return True
        return False

    def renew_lease(self, session_id: str, instance_id: str, ttl_s: float = DEFAULT_LEASE_S) -> None:
        path = self._path(session_id, ".lease")
        held = self._read_lease(path)
        if held is not None and held["owner"] == instance_id:
            path.write_text(self._lease_body(instance_id, ttl_s), encoding="utf-8")

    def release_lease(self, session_id: str, instance_id: str) -> None:
        path = self._path(session_id, ".lease")
        held = self._read_lease(path)
        if held is not None and held["owner"] == instance_id:
            path.unlink(missing_ok=True)


def store_from_env() -> Optional[SessionStore]:
    """The store ``OPTICS_SESSION_STORE`` names (a folder), or None: sessions then stay in this process."""
    folder = os.environ.get(STORE_ENV, "").strip()
    return FileSessionStore(folder) if folder else None
