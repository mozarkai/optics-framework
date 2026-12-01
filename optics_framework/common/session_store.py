"""Pluggable durable store and distributed-lease interface for Optics sessions."""
from __future__ import annotations

import math
import os
import re
import socket
import sqlite3
import threading
import time
import uuid
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Optional
from urllib.parse import unquote

from optics_framework.common.error import Code, OpticsError
from optics_framework.common.models import SessionState, SessionStatus

ENV_SESSION_STORE = "OPTICS_SESSION_STORE"
ENV_SESSION_LEASE_TTL_S = "OPTICS_SESSION_LEASE_TTL_S"
ENV_INSTANCE_ID = "OPTICS_INSTANCE_ID"
DEFAULT_LEASE_TTL_S = 300.0

_SQLITE_PREFIX = "sqlite:///"
_SQLITE_MEMORY_DB = ":memory:"
_SQLITE_MEMORY_URIS = frozenset({"sqlite://:memory:", "sqlite:///:memory:"})
_STORE_HINT = "Use 'memory', 'sqlite://:memory:', or 'sqlite:///<path>'."
_CREATE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    owner_instance_id TEXT,
    lease_expires_at REAL,
    state_json TEXT NOT NULL,
    updated_at REAL NOT NULL
)
"""
_UPSERT_SQL = """
INSERT INTO sessions (session_id, status, owner_instance_id, lease_expires_at, state_json, updated_at)
VALUES (?, ?, ?, ?, ?, ?)
ON CONFLICT(session_id) DO UPDATE SET
    status = excluded.status,
    owner_instance_id = excluded.owner_instance_id,
    lease_expires_at = excluded.lease_expires_at,
    state_json = excluded.state_json,
    updated_at = excluded.updated_at
"""
_UPDATE_LEASE_SQL = (
    "UPDATE sessions SET owner_instance_id = ?, lease_expires_at = ?, state_json = ?, updated_at = ? "
    "WHERE session_id = ?"
)
_WINDOWS_DRIVE = re.compile(r"^/[A-Za-z]:")


class SessionOwnedElsewhere(OpticsError):
    """Another server instance currently holds the active lease for this session."""

    def __init__(self, session_id: str, owner_instance_id: Optional[str] = None) -> None:
        self.session_id = session_id
        self.owner_instance_id = owner_instance_id
        owner = owner_instance_id or "another server"
        super().__init__(
            Code.E0707,
            message=f"Session '{session_id}' is currently owned by instance '{owner}'.",
            meta={"session_id": session_id, "owner_instance_id": owner_instance_id},
            hint="Route requests to the owning server, or call /migrate after its current step finishes.",
        )


class SessionBusyError(OpticsError):
    """An action or stream is currently running on the session, so it cannot move now."""

    def __init__(self, session_id: str) -> None:
        self.session_id = session_id
        super().__init__(
            Code.E0707,
            message=f"Session '{session_id}' is busy with an active request or stream and cannot be moved.",
            meta={"session_id": session_id},
            hint="Wait for in-flight actions and SSE streams to finish before migrating or detaching.",
        )


class SessionNotMigratableError(OpticsError):
    """The session's driver cannot drop and reattach its live backend handle across processes."""

    def __init__(self, session_id: str, driver_type: Optional[str] = None) -> None:
        self.session_id = session_id
        self.driver_type = driver_type
        target = f"driver '{driver_type}'" if driver_type else "this driver"
        super().__init__(
            Code.E0105,
            message=f"Session '{session_id}' cannot migrate live state because {target} does not support session migration.",
            meta={"session_id": session_id, "driver_type": driver_type},
            hint="Keep requests routed to the origin server, or start a new session instead.",
        )


def _lease_can_be_acquired(state: SessionState, instance_id: str, now: float) -> bool:
    if state.status == SessionStatus.TERMINATED:
        return False
    if state.owner_instance_id in (None, instance_id):
        return True
    return state.lease_expires_at is not None and state.lease_expires_at <= now


def _lease_is_renewable(state: SessionState, instance_id: str, now: float) -> bool:
    if state.status == SessionStatus.TERMINATED or state.owner_instance_id != instance_id:
        return False
    return state.lease_expires_at is None or state.lease_expires_at > now


class SessionStore(ABC):
    """Durable state and lease interface backing SessionManager."""

    is_persistent: bool = False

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
    def list_states(self) -> Iterable[SessionState]:
        pass

    @abstractmethod
    def acquire_lease(self, session_id: str, instance_id: str, ttl: float) -> bool:
        pass

    @abstractmethod
    def renew_lease(self, session_id: str, instance_id: str, ttl: float) -> bool:
        pass

    @abstractmethod
    def release_lease(self, session_id: str, instance_id: str) -> None:
        pass

    def close(self) -> None:
        """Release any open connection or file handle held by the store."""


class InMemorySessionStore(SessionStore):
    """Single-process session store; keeps lease semantics explicit for parity and testing."""

    is_persistent: bool = False

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._states: dict[str, SessionState] = {}
        self._lock = threading.RLock()
        self._clock = clock

    def put_state(self, state: SessionState) -> None:
        with self._lock:
            self._states[state.session_id] = state.model_copy(deep=True)

    def get_state(self, session_id: str) -> Optional[SessionState]:
        with self._lock:
            state = self._states.get(session_id)
            return state.model_copy(deep=True) if state is not None else None

    def delete_state(self, session_id: str) -> None:
        with self._lock:
            self._states.pop(session_id, None)

    def list_states(self) -> Iterable[SessionState]:
        with self._lock:
            return [state.model_copy(deep=True) for state in self._states.values()]

    def acquire_lease(self, session_id: str, instance_id: str, ttl: float) -> bool:
        with self._lock:
            state = self._states.get(session_id)
            now = self._clock()
            if state is None or not _lease_can_be_acquired(state, instance_id, now):
                return False
            state.owner_instance_id = instance_id
            state.lease_expires_at = now + ttl
            state.updated_at = now
            return True

    def renew_lease(self, session_id: str, instance_id: str, ttl: float) -> bool:
        with self._lock:
            state = self._states.get(session_id)
            now = self._clock()
            if state is None or not _lease_is_renewable(state, instance_id, now):
                return False
            state.lease_expires_at = now + ttl
            state.updated_at = now
            return True

    def release_lease(self, session_id: str, instance_id: str) -> None:
        with self._lock:
            state = self._states.get(session_id)
            if state is not None and state.owner_instance_id == instance_id:
                state.owner_instance_id = None
                state.lease_expires_at = None
                state.updated_at = self._clock()


class SQLiteSessionStore(SessionStore):
    """Cross-process SQLite session store with immediate write-lock transactions for leasing."""

    is_persistent: bool = True

    def __init__(self, db_path: str | Path, clock: Callable[[], float] = time.time) -> None:
        self._lock = threading.RLock()
        self._clock = clock
        raw = str(db_path)
        self._is_memory = raw == _SQLITE_MEMORY_DB
        if self._is_memory:
            dsn = _SQLITE_MEMORY_DB
            is_new = False
            resolved: Optional[Path] = None
        else:
            resolved = Path(raw).expanduser().resolve()
            is_new = not resolved.exists()
            resolved.parent.mkdir(parents=True, exist_ok=True)
            dsn = str(resolved)
        self._db_path = dsn
        self._conn: Optional[sqlite3.Connection] = sqlite3.connect(
            dsn, check_same_thread=False, isolation_level=None, timeout=30.0
        )
        if is_new and resolved is not None:
            try:
                os.chmod(resolved, 0o600)
            except OSError:
                pass
        if not self._is_memory:
            self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._conn.execute(_CREATE_TABLE_SQL)

    def _connection(self) -> sqlite3.Connection:
        if self._conn is None:
            raise OpticsError(Code.E0701, message="SQLite session store is closed.")
        return self._conn

    def _run_write(self, fn: Callable[[sqlite3.Connection], object]) -> object:
        with self._lock:
            conn = self._connection()
            conn.execute("BEGIN IMMEDIATE")
            try:
                result = fn(conn)
                conn.execute("COMMIT")
                return result
            except BaseException:
                conn.execute("ROLLBACK")
                raise

    def put_state(self, state: SessionState) -> None:
        copy = state.model_copy(deep=True)
        payload = copy.model_dump_json()
        self._run_write(
            lambda conn: conn.execute(
                _UPSERT_SQL,
                (
                    copy.session_id,
                    copy.status.value,
                    copy.owner_instance_id,
                    copy.lease_expires_at,
                    payload,
                    copy.updated_at,
                ),
            )
        )

    def get_state(self, session_id: str) -> Optional[SessionState]:
        with self._lock:
            row = self._connection().execute(
                "SELECT state_json FROM sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
            return SessionState.model_validate_json(row[0]) if row is not None else None

    def delete_state(self, session_id: str) -> None:
        self._run_write(
            lambda conn: conn.execute("DELETE FROM sessions WHERE session_id = ?", (session_id,))
        )

    def list_states(self) -> Iterable[SessionState]:
        with self._lock:
            rows = self._connection().execute(
                "SELECT state_json FROM sessions ORDER BY updated_at ASC"
            ).fetchall()
            return [SessionState.model_validate_json(row[0]) for row in rows]

    def _update_lease_in_tx(
        self,
        conn: sqlite3.Connection,
        session_id: str,
        decide: Callable[[SessionState, float], Optional[tuple[Optional[str], Optional[float]]]],
    ) -> bool:
        row = conn.execute(
            "SELECT state_json FROM sessions WHERE session_id = ?", (session_id,)
        ).fetchone()
        if row is None:
            return False
        state = SessionState.model_validate_json(row[0])
        now = self._clock()
        decision = decide(state, now)
        if decision is None:
            return False
        owner, expires_at = decision
        state.owner_instance_id = owner
        state.lease_expires_at = expires_at
        state.updated_at = now
        conn.execute(
            _UPDATE_LEASE_SQL,
            (owner, expires_at, state.model_dump_json(), now, session_id),
        )
        return True

    def acquire_lease(self, session_id: str, instance_id: str, ttl: float) -> bool:
        def decide(state: SessionState, now: float) -> Optional[tuple[Optional[str], Optional[float]]]:
            if not _lease_can_be_acquired(state, instance_id, now):
                return None
            return instance_id, now + ttl

        return bool(self._run_write(lambda conn: self._update_lease_in_tx(conn, session_id, decide)))

    def renew_lease(self, session_id: str, instance_id: str, ttl: float) -> bool:
        def decide(state: SessionState, now: float) -> Optional[tuple[Optional[str], Optional[float]]]:
            if not _lease_is_renewable(state, instance_id, now):
                return None
            return instance_id, now + ttl

        return bool(self._run_write(lambda conn: self._update_lease_in_tx(conn, session_id, decide)))

    def release_lease(self, session_id: str, instance_id: str) -> None:
        def decide(state: SessionState, _now: float) -> Optional[tuple[Optional[str], Optional[float]]]:
            if state.owner_instance_id != instance_id:
                return None
            return None, None

        self._run_write(lambda conn: self._update_lease_in_tx(conn, session_id, decide))

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None


def default_instance_id() -> str:
    """Process identifier recorded as lease owner on stored session states."""
    configured = os.getenv(ENV_INSTANCE_ID, "").strip()
    if configured:
        return configured
    return f"{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:8]}"


def default_lease_ttl_s() -> float:
    """Session ownership lease TTL in seconds, read from OPTICS_SESSION_LEASE_TTL_S."""
    raw = os.getenv(ENV_SESSION_LEASE_TTL_S, "").strip()
    if not raw:
        return DEFAULT_LEASE_TTL_S
    try:
        value = float(raw)
    except ValueError as exc:
        raise OpticsError(
            Code.E0501,
            message=f"{ENV_SESSION_LEASE_TTL_S} must be a positive number of seconds (got {raw!r}).",
        ) from exc
    if not math.isfinite(value) or value <= 0:
        raise OpticsError(
            Code.E0501,
            message=f"{ENV_SESSION_LEASE_TTL_S} must be a positive finite number of seconds (got {raw!r}).",
        )
    return value


def _effective_store_spec(spec: Optional[str] = None) -> str:
    raw = spec if spec is not None else os.getenv(ENV_SESSION_STORE, "")
    return raw.strip() or "memory"


def is_shared_store_configured(spec: Optional[str] = None) -> bool:
    """True when a non-memory store backend is selected for multi-worker or shared sessions."""
    return _effective_store_spec(spec).lower() != "memory"


def _sqlite_path_from_uri(uri: str) -> str:
    if uri in _SQLITE_MEMORY_URIS:
        return _SQLITE_MEMORY_DB
    if not uri.startswith(_SQLITE_PREFIX):
        raise OpticsError(Code.E0501, message=f"Unsupported session store '{uri}'.", hint=_STORE_HINT)
    tail = unquote(uri[len(_SQLITE_PREFIX):])
    if _WINDOWS_DRIVE.match(tail):
        tail = tail.lstrip("/")
    if not tail:
        raise OpticsError(Code.E0501, message=f"SQLite session store path is empty in '{uri}'.", hint=_STORE_HINT)
    return tail


def create_session_store(spec: Optional[str] = None) -> SessionStore:
    """Build the configured SessionStore backend (defaults to InMemorySessionStore)."""
    effective = _effective_store_spec(spec)
    if effective.lower() == "memory":
        return InMemorySessionStore()
    if effective.lower().startswith("sqlite:"):
        return SQLiteSessionStore(_sqlite_path_from_uri(effective))
    raise OpticsError(Code.E0501, message=f"Unsupported session store '{effective}'.", hint=_STORE_HINT)
