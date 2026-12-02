"""Where every copy of ``optics serve`` keeps its sessions, so that any copy can take one up."""

import json
import math
import os
import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum
from threading import RLock
from typing import Any, Optional
from uuid import UUID, uuid4

from optics_framework.common.session_transfer import MoveSession, SessionSnapshot, SessionTransfer, TransferError

ENV_SESSION_STORE = "OPTICS_SESSION_STORE"
ENV_SESSION_LEASE_S = "OPTICS_SESSION_LEASE_S"
DEFAULT_LEASE_S = 30.0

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
        self.lease_s = lease_s
        if not os.path.exists(path):
            # The file holds each session's driver settings, which can carry a grid's credentials.
            os.close(os.open(path, os.O_CREAT | os.O_WRONLY, 0o600))
        with self._connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            self._initialize(db)

    def _initialize(self, db: sqlite3.Connection) -> None:
        db.execute(_SCHEMA)
        db.execute("CREATE TABLE IF NOT EXISTS store_identity (singleton INTEGER PRIMARY KEY, id TEXT NOT NULL)")
        db.execute("INSERT OR IGNORE INTO store_identity VALUES (1, ?)", (str(uuid4()),))
        self.store_id = UUID(db.execute("SELECT id FROM store_identity WHERE singleton = 1").fetchone()[0])
        db.execute("CREATE TABLE IF NOT EXISTS departures (sid TEXT PRIMARY KEY, destination TEXT, digest TEXT, ticket TEXT)")
        db.execute("CREATE TABLE IF NOT EXISTS arrivals (ticket TEXT PRIMARY KEY)")

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        try:
            yield db
        finally:
            db.close()

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        with self._connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    def add(self, session_id: str, recipe: dict[str, Any], state: dict[str, Any]) -> None:
        with self._connect() as db:
            db.execute(
                "INSERT INTO sessions (id, recipe, state, version, owner, lease_until) VALUES (?, ?, ?, 1, NULL, 0)",
                (session_id, json.dumps(recipe), json.dumps(state)),
            )

    def take(self, session_id: str, owner: str) -> tuple[Take, Optional[StoredSession]]:
        """Hold the session's lease for ``owner`` unless another server holds it and its lease still runs."""
        with self._transaction() as db:
            now = time.time()
            taken = db.execute(
                "UPDATE sessions SET owner = ?, lease_until = ? WHERE id = ? AND (owner IS NULL OR owner = ? OR lease_until < ?) "
                "AND COALESCE(json_extract(state, '$.pinned_to'), ?) = ?",
                (owner, now + self.lease_s, session_id, owner, now, owner, owner),
            ).rowcount
            row = db.execute(
                "SELECT id, recipe, state, version, owner, lease_until FROM sessions WHERE id = ?", (session_id,)
            ).fetchone()
        if row is None:
            return Take.MISSING, None
        stored = StoredSession(row[0], json.loads(row[1]), json.loads(row[2]), row[3], row[4], row[5])
        return (Take.TAKEN if taken else Take.HELD), stored

    def renew(self, session_id: str, owner: str) -> bool:
        with self._connect() as db:
            return db.execute(
                "UPDATE sessions SET lease_until = ? WHERE id = ? AND owner = ?",
                (time.time() + self.lease_s, session_id, owner),
            ).rowcount == 1

    def give_back(self, session_id: str, owner: str, state: Optional[dict[str, Any]],
                  *, release: bool = True) -> Optional[int]:
        """Checkpoint under the current lease. Another local request or stream may still need it."""
        encoded = json.dumps(state) if state is not None else None
        with self._connect() as db:
            row = db.execute(
                "UPDATE sessions SET state = COALESCE(?, state), version = version + ?, "
                "owner = CASE WHEN ? THEN NULL ELSE owner END, lease_until = CASE WHEN ? THEN 0 ELSE lease_until END "
                "WHERE id = ? AND owner = ? RETURNING version",
                (encoded, int(encoded is not None), release, release, session_id, owner),
            ).fetchone()
        return row[0] if row else None

    def _idle_snapshot(self, db: sqlite3.Connection, sid: str) -> SessionSnapshot:
        row = db.execute("SELECT recipe, state, owner FROM sessions WHERE id = ?", (sid,)).fetchone()
        if row is None:
            raise TransferError(404, "Session not found")
        recipe, state, owner = row
        if owner is not None:
            raise TransferError(409, "A request or stream is using this session.")
        state = json.loads(state)
        if state.get("pinned_to") or not state.get("driver"):
            raise TransferError(409, "The session needs a live, reattachable driver to move.")
        return SessionSnapshot(source=self.store_id, session_id=UUID(sid), recipe=json.loads(recipe), state=state)

    def export(self, sid: str) -> SessionSnapshot:
        with self._connect() as db:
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
            if self._idle_snapshot(db, sid).digest() != move.digest:
                raise TransferError(409, "Session state changed. Export it again before moving.")
            ticket = uuid4()
            db.execute("INSERT INTO departures VALUES (?, ?, ?, ?)", (sid, str(move.destination), move.digest, str(ticket)))
            db.execute("DELETE FROM sessions WHERE id = ?", (sid,))
            return ticket

    def accept(self, transfer: SessionTransfer) -> None:
        """Install a verified transfer exactly once, even if two destination workers import it."""
        snapshot = transfer.snapshot
        sid, ticket = str(snapshot.session_id), str(transfer.release.transfer_id)
        with self._transaction() as db:
            current = db.execute("SELECT state FROM sessions WHERE id = ?", (sid,)).fetchone()
            if current and json.loads(current[0]).get("incarnation") == ticket:
                return
            if current or db.execute("SELECT 1 FROM arrivals WHERE ticket = ?", (ticket,)).fetchone():
                raise TransferError(409, "Session ID is in use or this transfer has already ended.")
            state = snapshot.state.model_copy(update={"incarnation": ticket}).model_dump(mode="json")
            db.execute("INSERT INTO arrivals VALUES (?)", (ticket,))
            db.execute("DELETE FROM departures WHERE sid = ?", (sid,))
            db.execute("INSERT INTO sessions VALUES (?, ?, ?, 1, NULL, 0)",
                       (sid, json.dumps(snapshot.recipe), json.dumps(state)))

    def remove(self, session_id: str, owner: str, idle_version: int | None, incarnation: str | None) -> bool:
        """End the session for good, unless another server holds it now."""
        with self._connect() as db:
            return db.execute(
                "DELETE FROM sessions WHERE id = ? AND (owner = ? OR "
                "(owner IS NULL AND version = ? AND json_extract(state, '$.incarnation') IS ?))",
                (session_id, owner, idle_version, incarnation),
            ).rowcount == 1

    def exists(self, session_id: str) -> bool:
        with self._connect() as db:
            return db.execute("SELECT 1 FROM sessions WHERE id = ?", (session_id,)).fetchone() is not None


class InMemorySessionStore(SessionStore):
    """Use the same transactional ownership and transfer rules for a single server."""

    durable = False

    def __init__(self):
        self.path = ":memory:"
        self.lease_s = DEFAULT_LEASE_S
        self._lock = RLock()
        self._db = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False)
        self._initialize(self._db)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            yield self._db

    def close(self) -> None:
        self._db.close()


def store_from_env() -> Optional[SessionStore]:
    """The store the operator named for ``optics serve`` in ``OPTICS_SESSION_STORE``; None keeps sessions in this process."""
    path = os.getenv(ENV_SESSION_STORE, "").strip()
    if not path:
        return None
    return SessionStore(path, float(os.getenv(ENV_SESSION_LEASE_S, DEFAULT_LEASE_S)))
