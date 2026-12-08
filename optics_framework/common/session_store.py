"""Where every copy of ``optics serve`` keeps its sessions, so that any copy can take one up."""

import json
import os
import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum
from typing import Any, Optional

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

    def __init__(self, path: str, lease_s: float = DEFAULT_LEASE_S):
        self.path = path
        self.lease_s = lease_s
        # The file holds each session's driver settings, which can carry a grid's credentials.
        if not os.path.exists(path):
            os.close(os.open(path, os.O_CREAT | os.O_WRONLY, 0o600))
        _keep_private(path)
        with self._connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute(_SCHEMA)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        try:
            yield db
        finally:
            db.close()

    @contextmanager
    def _locked(self) -> Iterator[sqlite3.Connection]:
        """A write transaction that holds SQLite's write lock before anything reads the clock, so waiting for the lock
        never shortens a lease it grants or renews."""
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
            except BaseException:
                db.execute("ROLLBACK")
                raise
            db.execute("COMMIT")

    def add(self, session_id: str, recipe: dict[str, Any], state: dict[str, Any]) -> None:
        with self._connect() as db:
            db.execute(
                "INSERT INTO sessions (id, recipe, state, version, owner, lease_until) VALUES (?, ?, ?, 1, NULL, 0)",
                (session_id, json.dumps(recipe), json.dumps(state)),
            )

    def take(self, session_id: str, owner: str) -> tuple[Take, Optional[StoredSession]]:
        """Hold the session's lease for ``owner`` unless another server holds it and its lease still runs."""
        with self._locked() as db:
            now = time.time()
            rows = db.execute(
                "UPDATE sessions SET owner = ?, lease_until = ? WHERE id = ? AND (owner IS NULL OR owner = ? OR lease_until < ?) "
                "RETURNING id, recipe, state, version, owner, lease_until",
                (owner, now + self.lease_s, session_id, owner, now),
            ).fetchall()
            taken = bool(rows)
            if not taken:
                rows = db.execute(
                    "SELECT id, recipe, state, version, owner, lease_until FROM sessions WHERE id = ?", (session_id,)
                ).fetchall()
        if not rows:
            return Take.MISSING, None
        row = rows[0]
        stored = StoredSession(row[0], json.loads(row[1]), json.loads(row[2]), row[3], row[4], row[5])
        return (Take.TAKEN if taken else Take.HELD), stored

    def renew(self, session_id: str, owner: str) -> bool:
        with self._locked() as db:
            return db.execute(
                "UPDATE sessions SET lease_until = ? WHERE id = ? AND owner = ?",
                (time.time() + self.lease_s, session_id, owner),
            ).rowcount == 1

    def give_back(self, session_id: str, owner: str, state: Optional[dict[str, Any]]) -> Optional[int]:
        """Let go of the lease, saving ``state`` as the next version when it changed; the version the store now has, or None when ``owner`` no longer held it."""
        with self._connect() as db:
            if state is None:
                cursor = db.execute(
                    "UPDATE sessions SET owner = NULL, lease_until = 0 WHERE id = ? AND owner = ? RETURNING version",
                    (session_id, owner),
                )
            else:
                cursor = db.execute(
                    "UPDATE sessions SET owner = NULL, lease_until = 0, state = ?, version = version + 1 "
                    "WHERE id = ? AND owner = ? RETURNING version",
                    (json.dumps(state), session_id, owner),
                )
            row = cursor.fetchone()
        return row[0] if row else None

    def save(self, session_id: str, owner: str, state: dict[str, Any]) -> Optional[int]:
        """Save ``state`` as the next version and keep the lease; the new version, or None when ``owner`` no longer held it."""
        with self._connect() as db:
            row = db.execute(
                "UPDATE sessions SET state = ?, version = version + 1 WHERE id = ? AND owner = ? RETURNING version",
                (json.dumps(state), session_id, owner),
            ).fetchone()
        return row[0] if row else None

    def remove(self, session_id: str, owner: str) -> bool:
        """End the session for good; False when another server holds it now, so it is still that server's."""
        with self._locked() as db:
            if db.execute("DELETE FROM sessions WHERE id = ? AND (owner IS NULL OR owner = ?)", (session_id, owner)).rowcount:
                return True
            return db.execute("SELECT 1 FROM sessions WHERE id = ?", (session_id,)).fetchone() is None

    def exists(self, session_id: str) -> bool:
        with self._connect() as db:
            return db.execute("SELECT 1 FROM sessions WHERE id = ?", (session_id,)).fetchone() is not None

    def recipe(self, session_id: str) -> Optional[dict[str, Any]]:
        """What the session was started from, without taking its lease; None when no server has it."""
        with self._connect() as db:
            row = db.execute("SELECT recipe FROM sessions WHERE id = ?", (session_id,)).fetchone()
        return json.loads(row[0]) if row else None


def _keep_private(path: str) -> None:
    """Let only the store's owner read it, and the WAL files beside it, even when they were made with a wider umask."""
    for name in (path, f"{path}-wal", f"{path}-shm"):
        if os.path.exists(name) and os.stat(name).st_mode & 0o077:
            os.chmod(name, 0o600)


def store_from_env() -> Optional[SessionStore]:
    """The store the operator named for ``optics serve`` in ``OPTICS_SESSION_STORE``; None keeps sessions in this process."""
    path = os.getenv(ENV_SESSION_STORE, "").strip()
    if not path:
        return None
    # A file path, as --session-store gives it: SQLite reads ":memory:" as a database each connection makes anew.
    return SessionStore(os.path.abspath(os.path.expanduser(path)), float(os.getenv(ENV_SESSION_LEASE_S, DEFAULT_LEASE_S)))
