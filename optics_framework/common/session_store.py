"""Where every copy of ``optics serve`` keeps its sessions, so that any copy can take one up."""

import hashlib
import hmac
import json
import math
import os
import sqlite3
import time
from collections.abc import Iterator
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass, replace
from enum import Enum
from pathlib import Path
from threading import RLock
from typing import Any, Optional
from uuid import UUID, uuid4

from optics_framework.common.error import Code, OpticsError
from optics_framework.common.session_transfer import MoveSession, SessionSnapshot, SessionTransfer, TransferError

ENV_MAX_SESSIONS = "OPTICS_MAX_SESSIONS_PER_CALLER"
ENV_SESSION_STORE = "OPTICS_SESSION_STORE"
ENV_SESSION_LEASE_S = "OPTICS_SESSION_LEASE_S"
DEFAULT_LEASE_S = 30.0
MAX_PENDING_EVENTS = 1024
LOCAL_ENDPOINT_PREFIX = "store-sha256:"
PORTABLE_ENDPOINT_PREFIX = "hmac-sha256:"
ENV_TRANSFER_KEY = "OPTICS_SESSION_TRANSFER_KEY"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    recipe TEXT NOT NULL,
    state TEXT NOT NULL,
    version INTEGER NOT NULL,
    owner TEXT,
    lease_until REAL NOT NULL
)
"""


def require_capacity(caller: str | None, running: int, limit: int | None) -> None:
    if limit is not None and running >= limit:
        who = f"Caller '{caller}'" if caller else "This server"
        raise TransferError(429, f"{who} already runs {running} of the {limit} sessions {ENV_MAX_SESSIONS} allows; "
                                 "stop one with DELETE /v1/sessions/{session_id}/stop first")


class Take(Enum):
    TAKEN = "taken"
    HELD = "held"
    MISSING = "missing"


@dataclass(frozen=True)
class StoredSession:
    """A session as the store keeps it: the request that started it and what has changed since."""

    session_id: str
    recipe: dict[str, Any]
    state: dict[str, Any]
    version: int
    owner: Optional[str]
    lease_until: float


class SessionStore:
    """Sessions in one SQLite file that every server process on the host opens.

    A server holds a session's lease while it serves a request for it. Every write names the server
    that holds the lease, so a server whose lease ran out (it hung, or it was killed and came back)
    can no longer change or end a session that another server has taken up.
    """

    durable = True

    def __init__(self, path: str, lease_s: float = DEFAULT_LEASE_S):
        if not math.isfinite(lease_s) or lease_s <= 0:
            raise ValueError(f"{ENV_SESSION_LEASE_S} must be positive and finite")
        self.path = path
        self._dispatch_dir = Path(str(Path(path).resolve()) + ".dispatch")
        self.lease_s = lease_s
        if not os.path.exists(path):
            # The file holds each session's driver settings, which can carry a grid's credentials.
            os.close(os.open(path, os.O_CREAT | os.O_WRONLY, 0o600))
        with self._connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
        with self._transaction() as db:
            self._initialize(db)

    def _initialize(self, db: sqlite3.Connection) -> None:
        db.execute(_SCHEMA)
        db.execute("CREATE TABLE IF NOT EXISTS store_identity (singleton INTEGER PRIMARY KEY, id TEXT NOT NULL)")
        db.execute("INSERT OR IGNORE INTO store_identity VALUES (1, ?)", (str(uuid4()),))
        self.store_id = UUID(db.execute("SELECT id FROM store_identity WHERE singleton = 1").fetchone()[0])
        db.execute("CREATE TABLE IF NOT EXISTS departures (sid TEXT PRIMARY KEY, destination TEXT, digest TEXT, ticket TEXT)")
        db.execute("CREATE TABLE IF NOT EXISTS named_departures (sid TEXT PRIMARY KEY REFERENCES departures(sid) "
                   "ON DELETE CASCADE, caller TEXT NOT NULL)")
        db.execute("CREATE TABLE IF NOT EXISTS session_starts (token TEXT PRIMARY KEY, caller TEXT, expires REAL NOT NULL)")
        db.execute("CREATE TABLE IF NOT EXISTS arrivals (ticket TEXT PRIMARY KEY)")
        db.execute("CREATE TABLE IF NOT EXISTS endpoint_key (singleton INTEGER PRIMARY KEY, secret BLOB NOT NULL)")
        db.execute("INSERT OR IGNORE INTO endpoint_key VALUES (1, randomblob(32))")
        self._local_key = db.execute("SELECT secret FROM endpoint_key WHERE singleton = 1").fetchone()[0]
        db.execute("CREATE TABLE IF NOT EXISTS streams (token TEXT PRIMARY KEY, sid TEXT NOT NULL REFERENCES sessions(id) "
                   "ON DELETE CASCADE, expires REAL NOT NULL)")
        db.execute("CREATE INDEX IF NOT EXISTS streams_by_session ON streams(sid, expires)")
        db.execute("CREATE TABLE IF NOT EXISTS pending_events (sid TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE, "
                   "seq INTEGER NOT NULL, event TEXT NOT NULL, PRIMARY KEY(sid, seq))")
        db.execute("CREATE TABLE IF NOT EXISTS event_reservations ("
                   "token TEXT PRIMARY KEY REFERENCES streams(token) ON DELETE CASCADE, "
                   "sid TEXT NOT NULL, seq INTEGER NOT NULL, UNIQUE(sid, seq), "
                   "FOREIGN KEY(sid, seq) REFERENCES pending_events(sid, seq) ON DELETE CASCADE)")
        if db.execute("PRAGMA user_version").fetchone()[0] == 0:
            for sid, encoded in db.execute("SELECT id, state FROM sessions"):
                state = json.loads(encoded)
                self._unpack_state(db, sid, state)
                db.execute("UPDATE sessions SET state = ? WHERE id = ?", (json.dumps(state), sid))
            db.execute("PRAGMA user_version = 1")

    @staticmethod
    def transfer_key_id() -> str:
        key = os.environ.get(ENV_TRANSFER_KEY, "").encode()
        return hmac.digest(key, b"optics-endpoint-key-id", "sha256").hex() if key else ""

    def fingerprint(self, endpoint: str | None, *, local: bool = False) -> str | None:
        if endpoint is None:
            return None
        key = b"" if local else os.environ.get(ENV_TRANSFER_KEY, "").encode()
        prefix = PORTABLE_ENDPOINT_PREFIX if key else LOCAL_ENDPOINT_PREFIX
        return prefix + hmac.digest(key or self._local_key, b"optics-endpoint-v1/" + endpoint.encode(), "sha256").hex()

    def _unpack_state(self, db: sqlite3.Connection, sid: str, state: dict) -> None:
        """Install the portable event queue and upgrade bindings written before endpoint fingerprints."""
        events = state.pop("pending_events", [])
        db.executemany("INSERT INTO pending_events VALUES (?, ?, ?)",
                       ((sid, seq, json.dumps(event)) for seq, event in enumerate(events[-MAX_PENDING_EVENTS:], 1)))
        binding = state.get("driver") or {}
        endpoint = binding.get("endpoint")
        if endpoint and not endpoint.startswith((PORTABLE_ENDPOINT_PREFIX, LOCAL_ENDPOINT_PREFIX)):
            binding["endpoint"] = self.fingerprint(endpoint)
            binding["local_endpoint"] = self.fingerprint(endpoint, local=True)
            binding["endpoint_key_id"] = self.transfer_key_id()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        try:
            db.execute("PRAGMA foreign_keys=ON")
            yield db
        finally:
            db.close()

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        with self._connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    def belongs_to(self, sid: str, caller: str | None) -> bool:
        """Keep the caller of a released session for an idempotent migration retry."""
        with self._connect() as db:
            row = db.execute(
                "SELECT json_extract(recipe, '$.rest_caller') FROM sessions WHERE id = ? UNION ALL "
                "SELECT n.caller FROM departures d LEFT JOIN named_departures n USING (sid) WHERE d.sid = ?",
                (sid, sid),
            ).fetchone()
            return row is not None and row[0] == caller

    @staticmethod
    def _require_capacity(db: sqlite3.Connection, caller: str | None, limit: int) -> None:
        db.execute("DELETE FROM session_starts WHERE expires < ?", (time.time(),))
        running = db.execute(
            "SELECT (SELECT count(*) FROM sessions WHERE json_extract(recipe, '$.rest_caller') IS ? "
            "AND json_extract(recipe, '$.rest_exempt') IS NOT 1) + "
            "(SELECT count(*) FROM session_starts WHERE caller IS ?)", (caller, caller),
        ).fetchone()[0]
        require_capacity(caller, running, limit)

    def reserve_start(self, token: str, caller: str | None, limit: int) -> None:
        with self._transaction() as db:
            self._require_capacity(db, caller, limit)
            db.execute("INSERT INTO session_starts VALUES (?, ?, ?)", (token, caller, time.time() + self.lease_s))

    def renew_start(self, token: str) -> bool:
        with self._transaction() as db:
            now = time.time()
            return db.execute("UPDATE session_starts SET expires = ? WHERE token = ? AND expires >= ?",
                              (now + self.lease_s, token, now)).rowcount == 1

    def release_start(self, token: str) -> None:
        with self._connect() as db:
            db.execute("DELETE FROM session_starts WHERE token = ?", (token,))

    def add(self, session_id: str, recipe: dict[str, Any], state: dict[str, Any], *, start_slot: str | None = None) -> None:
        with self._transaction() as db:
            if start_slot is not None and not db.execute(
                "DELETE FROM session_starts WHERE token = ? AND caller IS ? AND expires >= ?",
                (start_slot, recipe.get("rest_caller"), time.time()),
            ).rowcount:
                raise TransferError(409, "The session start reservation expired. Retry the start.")
            db.execute(
                "INSERT INTO sessions (id, recipe, state, version, owner, lease_until) VALUES (?, ?, ?, 1, NULL, 0)",
                (session_id, json.dumps(recipe), json.dumps(state)),
            )

    def take(self, session_id: str, owner: str) -> tuple[Take, Optional[StoredSession]]:
        """An expired lease can move once its last admitted backend command has finished."""
        with self._transaction() as db:
            row = db.execute("SELECT id, recipe, state, version, owner, lease_until FROM sessions WHERE id = ?",
                             (session_id,)).fetchone()
            if row is None:
                return Take.MISSING, None
            stored = StoredSession(row[0], json.loads(row[1]), json.loads(row[2]), row[3], row[4], row[5])
            now = time.time()
            if stored.state.get("pinned_to") not in (None, owner):
                return Take.HELD, stored
            active_lease = stored.owner is not None and stored.lease_until >= now
            if stored.owner != owner and (active_lease or self._dispatch_busy(session_id)):
                return Take.HELD, stored
            until = now + self.lease_s
            db.execute("UPDATE sessions SET owner = ?, lease_until = ? WHERE id = ?", (owner, until, session_id))
            return Take.TAKEN, replace(stored, owner=owner, lease_until=until)

    @staticmethod
    def _require_owner(db: sqlite3.Connection, sid: str, owner: str) -> None:
        if not db.execute("SELECT 1 FROM sessions WHERE id = ? AND owner = ? AND lease_until >= ?",
                          (sid, owner, time.time())).fetchone():
            raise OpticsError(Code.E0109, message="The session lease has been lost.")

    def require_owner(self, sid: str, owner: str) -> None:
        with self._connect() as db:
            self._require_owner(db, sid, owner)

    def _dispatch_path(self, sid: str) -> Path:
        return self._dispatch_dir / hashlib.sha256(sid.encode()).hexdigest()

    @contextmanager
    def _hold_dispatch(self, sid: str) -> Iterator[None]:
        # A read transaction on this session's empty SQLite file holds an OS lock until
        # the command finishes or the process exits. It never holds the store's writer lock.
        self._dispatch_dir.mkdir(mode=0o700, exist_ok=True)
        with closing(sqlite3.connect(self._dispatch_path(sid), timeout=0)) as guard:
            guard.execute("BEGIN")
            guard.execute("SELECT count(*) FROM sqlite_schema").fetchone()
            yield

    def _dispatch_busy(self, sid: str) -> bool:
        path = self._dispatch_path(sid)
        if not path.exists():
            return False
        with closing(sqlite3.connect(path, timeout=0)) as guard:
            try:
                guard.execute("BEGIN EXCLUSIVE")
            except sqlite3.OperationalError as exc:
                if exc.sqlite_errorcode == sqlite3.SQLITE_BUSY:
                    return True
                raise
        return False

    def _forget_dispatch(self, sid: str) -> None:
        if self.durable:
            self._dispatch_path(sid).unlink(missing_ok=True)

    @contextmanager
    def dispatch(self, sid: str, owner: str) -> Iterator[None]:
        """Admit a command atomically with ownership checks, then protect only its session."""
        with ExitStack() as command:
            with self._transaction() as db:
                self._require_owner(db, sid, owner)
                command.enter_context(self._hold_dispatch(sid))
            yield

    def record_backend(self, sid: str, owner: str, binding: dict) -> None:
        """Publish only the remote handle before setup sends another driver command."""
        with self._transaction() as db:
            updated = db.execute(
                "UPDATE sessions SET state = json_set(state, '$.driver', json(?), '$.pinned_to', NULL), version = version + 1 "
                "WHERE id = ? AND owner = ? AND lease_until >= ?", (json.dumps(binding), sid, owner, time.time()),
            ).rowcount
            if not updated:
                raise OpticsError(Code.E0109, message="The lease was lost while opening the backend.")

    def verify_endpoint(self, sid: str, owner: str, expected: str | None, endpoint: str | None) -> None:
        if not expected:
            return
        local = expected.startswith(LOCAL_ENDPOINT_PREFIX)
        if expected != self.fingerprint(endpoint, local=local):
            raise OpticsError(Code.E0110, message="The destination resolves a different driver endpoint.")
        if not local:
            # The imported fingerprint uses the deployment key. Pin its verified local equivalent
            # before any network probe so a retry also works after key rotation.
            with self._transaction() as db:
                updated = db.execute(
                    "UPDATE sessions SET state = json_set(state, '$.driver.local_endpoint', ?, '$.driver.endpoint_key_id', ?), "
                    "version = version + 1 WHERE id = ? AND owner = ? AND lease_until >= ? "
                    "AND json_extract(state, '$.driver.endpoint') = ?",
                    (self.fingerprint(endpoint, local=True), self.transfer_key_id(), sid, owner, time.time(), expected),
                ).rowcount
                if not updated:
                    raise OpticsError(Code.E0109, message="The session changed while verifying its endpoint.")

    def renew(self, session_id: str, owner: str) -> bool:
        with self._transaction() as db:
            now = time.time()
            return db.execute(
                "UPDATE sessions SET lease_until = ? WHERE id = ? AND owner = ? AND lease_until >= ?",
                (now + self.lease_s, session_id, owner, now),
            ).rowcount == 1

    def give_back(self, session_id: str, owner: str, state: Optional[dict[str, Any]],
                  *, release: bool = True) -> Optional[int]:
        """Checkpoint under the current lease. Another local request or stream may still need it."""
        encoded = json.dumps(state) if state is not None else None
        with self._transaction() as db:
            row = db.execute(
                "UPDATE sessions SET state = COALESCE(?, state), version = version + ?, "
                "owner = CASE WHEN ? THEN NULL ELSE owner END, lease_until = CASE WHEN ? THEN 0 ELSE lease_until END "
                "WHERE id = ? AND owner = ? AND lease_until >= ? RETURNING version",
                (encoded, int(encoded is not None), release, release, session_id, owner, time.time()),
            ).fetchone()
        return row[0] if row else None

    def open_stream(self, sid: str, token: str) -> None:
        with self._transaction() as db:
            now = time.time()
            db.execute("DELETE FROM streams WHERE sid = ? AND expires < ?", (sid, now))
            opened = db.execute("INSERT INTO streams SELECT ?, id, ? FROM sessions WHERE id = ?",
                                (token, now + self.lease_s, sid)).rowcount
            if not opened:
                raise TransferError(404, "Session not found")

    def renew_stream(self, token: str) -> bool:
        with self._transaction() as db:
            now = time.time()
            return db.execute("UPDATE streams SET expires = ? WHERE token = ? AND expires >= ?",
                              (now + self.lease_s, token, now)).rowcount == 1

    def close_stream(self, token: str) -> None:
        with self._connect() as db:
            db.execute("DELETE FROM streams WHERE token = ?", (token,))

    def append_event(self, sid: str, owner: str, event: dict) -> None:
        with self._transaction() as db:
            if not db.execute("SELECT 1 FROM sessions WHERE id = ? AND owner = ? AND lease_until >= ?",
                              (sid, owner, time.time())).fetchone():
                raise OpticsError(Code.E0109, message="The session lease was lost before the event could be saved.")
            seq = db.execute("SELECT COALESCE(MAX(seq), 0) + 1 FROM pending_events WHERE sid = ?", (sid,)).fetchone()[0]
            db.execute("INSERT INTO pending_events VALUES (?, ?, ?)", (sid, seq, json.dumps(event)))
            db.execute("DELETE FROM pending_events WHERE sid = ? AND seq <= ? AND seq NOT IN "
                       "(SELECT r.seq FROM event_reservations r JOIN streams s USING (token) WHERE r.sid = ? AND s.expires >= ?)",
                       (sid, seq - MAX_PENDING_EVENTS, sid, time.time()))

    def reserve_event(self, sid: str, token: str) -> dict | None:
        with self._connect() as db:
            if not db.execute("SELECT 1 FROM pending_events WHERE sid = ? LIMIT 1", (sid,)).fetchone():
                return None
        with self._transaction() as db:
            now = time.time()
            db.execute("DELETE FROM streams WHERE sid = ? AND expires < ?", (sid, now))
            db.execute("INSERT OR IGNORE INTO event_reservations (token, sid, seq) "
                       "SELECT s.token, e.sid, e.seq FROM streams s JOIN pending_events e ON e.sid = s.sid "
                       "WHERE s.token = ? AND s.sid = ? AND e.seq NOT IN "
                       "(SELECT seq FROM event_reservations WHERE sid = ?) ORDER BY e.seq LIMIT 1", (token, sid, sid))
            row = db.execute("SELECT event FROM pending_events JOIN event_reservations USING (sid, seq) "
                             "WHERE token = ? AND sid = ?", (token, sid)).fetchone()
            return json.loads(row[0]) if row else None

    def acknowledge_event(self, sid: str, token: str) -> None:
        with self._connect() as db:
            db.execute("DELETE FROM pending_events WHERE sid = ? AND seq = "
                       "(SELECT r.seq FROM event_reservations r JOIN streams s USING (token) "
                       "WHERE r.sid = ? AND r.token = ? AND s.expires >= ?)", (sid, sid, token, time.time()))

    def _idle_snapshot(self, db: sqlite3.Connection, sid: str) -> SessionSnapshot:
        row = db.execute("SELECT recipe, state, owner, lease_until FROM sessions WHERE id = ?", (sid,)).fetchone()
        if row is None:
            raise TransferError(404, "Session not found")
        recipe, state, owner, lease_until = row
        now = time.time()
        subscribed = db.execute("SELECT 1 FROM streams WHERE sid = ? AND expires >= ?", (sid, now)).fetchone()
        if (owner is not None and lease_until >= now) or subscribed or self._dispatch_busy(sid):
            raise TransferError(409, "A request or stream is using this session.")
        if owner is not None:
            db.execute("UPDATE sessions SET owner = NULL, lease_until = 0 WHERE id = ?", (sid,))
        state = json.loads(state)
        binding = state.get("driver") or {}
        if binding.get("local_endpoint") and binding.get("endpoint_key_id") != self.transfer_key_id():
            binding["endpoint"] = binding["local_endpoint"]
        tail = db.execute("SELECT event FROM pending_events WHERE sid = ? ORDER BY seq DESC LIMIT ?",
                          (sid, MAX_PENDING_EVENTS)).fetchall()
        state["pending_events"] = [json.loads(event) for event, in reversed(tail)]
        if state.get("pinned_to") or not state.get("driver"):
            raise TransferError(409, "The session needs a live, reattachable driver to move.")
        return SessionSnapshot(source=self.store_id, session_id=UUID(sid), recipe=json.loads(recipe), state=state)

    def export(self, sid: str) -> SessionSnapshot:
        with self._transaction() as db:
            return self._idle_snapshot(db, sid)

    def depart(self, sid: str, move: MoveSession) -> UUID:
        """Remove the live row and record its release together. Retrying returns the same ticket."""
        if move.destination == self.store_id:
            raise TransferError(409, "The destination shares this store. Use migrate without a body.")
        with self._transaction() as db:
            prior = db.execute("SELECT destination, digest, ticket FROM departures WHERE sid = ?", (sid,)).fetchone()
            if prior is not None:
                if prior[:2] == (str(move.destination), move.digest):
                    return UUID(prior[2])
                raise TransferError(409, "This session has already moved.")
            snapshot = self._idle_snapshot(db, sid)
            endpoint = snapshot.state.driver.endpoint
            if endpoint and not endpoint.startswith(PORTABLE_ENDPOINT_PREFIX):
                raise TransferError(409, "Export again with the current transfer key before migrating.")
            if snapshot.digest() != move.digest:
                raise TransferError(409, "Session state changed. Export it again before moving.")
            ticket = uuid4()
            db.execute("INSERT INTO departures VALUES (?, ?, ?, ?)", (sid, str(move.destination), move.digest, str(ticket)))
            caller = snapshot.recipe.get("rest_caller")
            if caller is not None:
                db.execute("INSERT INTO named_departures VALUES (?, ?)", (sid, caller))
            db.execute("DELETE FROM sessions WHERE id = ?", (sid,))
            self._forget_dispatch(sid)
            return ticket

    def accept(self, transfer: SessionTransfer, limit: int | None = None) -> None:
        """Install a verified transfer exactly once, even if two destination workers import it."""
        snapshot = transfer.snapshot
        sid, ticket = str(snapshot.session_id), str(transfer.release.transfer_id)
        with self._transaction() as db:
            current = db.execute("SELECT state FROM sessions WHERE id = ?", (sid,)).fetchone()
            if current and json.loads(current[0]).get("incarnation") == ticket:
                return
            if current or db.execute("SELECT 1 FROM arrivals WHERE ticket = ?", (ticket,)).fetchone():
                raise TransferError(409, "Session ID is in use or this transfer has already ended.")
            caller = snapshot.recipe.get("rest_caller")
            departure = db.execute("SELECT n.caller FROM departures d LEFT JOIN named_departures n USING (sid) WHERE d.sid = ?",
                                   (sid,)).fetchone()
            if departure and departure[0] != caller:
                raise TransferError(409, "Session ID belongs to a different caller.")
            if limit is not None:
                self._require_capacity(db, caller, limit)
            state = snapshot.state.model_copy(update={"incarnation": ticket}).model_dump(mode="json")
            db.execute("INSERT INTO arrivals VALUES (?)", (ticket,))
            db.execute("DELETE FROM departures WHERE sid = ?", (sid,))
            db.execute("INSERT INTO sessions VALUES (?, ?, ?, 1, NULL, 0)", (sid, json.dumps(snapshot.recipe), "{}"))
            self._unpack_state(db, sid, state)
            db.execute("UPDATE sessions SET state = ? WHERE id = ?", (json.dumps(state), sid))

    def remove(self, session_id: str, owner: str, idle_version: int | None, incarnation: str | None) -> bool:
        """End the session for good, unless another server holds it now."""
        with self._transaction() as db:
            if self._dispatch_busy(session_id):
                return False
            removed = db.execute(
                "DELETE FROM sessions WHERE id = ? AND ((owner = ? AND lease_until >= ?) OR "
                "(owner IS NULL AND version = ? AND json_extract(state, '$.incarnation') IS ?))",
                (session_id, owner, time.time(), idle_version, incarnation),
            ).rowcount == 1
            if removed:
                self._forget_dispatch(session_id)
            return removed

    def exists(self, session_id: str) -> bool:
        with self._connect() as db:
            return db.execute("SELECT 1 FROM sessions WHERE id = ?", (session_id,)).fetchone() is not None


class InMemorySessionStore(SessionStore):
    """Use the same transactional ownership and transfer rules for a single server."""

    durable = False

    def __init__(self):
        self.path = ":memory:"
        self.lease_s = DEFAULT_LEASE_S
        self._active_commands: dict[str, int] = {}
        self._lock = RLock()
        self._db = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False)
        self._db.execute("PRAGMA foreign_keys=ON")
        with self._transaction() as db:
            self._initialize(db)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            yield self._db

    @contextmanager
    def _hold_dispatch(self, sid: str) -> Iterator[None]:
        self._active_commands[sid] = self._active_commands.get(sid, 0) + 1
        try:
            yield
        finally:
            with self._lock:
                self._active_commands[sid] -= 1
                if not self._active_commands[sid]:
                    del self._active_commands[sid]

    def _dispatch_busy(self, sid: str) -> bool:
        return sid in self._active_commands

    def close(self) -> None:
        self._db.close()


def store_from_env() -> Optional[SessionStore]:
    """The store the operator named for ``optics serve`` in ``OPTICS_SESSION_STORE``; None keeps sessions in this process."""
    path = os.getenv(ENV_SESSION_STORE)
    if not path:
        return None
    return SessionStore(path, float(os.getenv(ENV_SESSION_LEASE_S, DEFAULT_LEASE_S)))
