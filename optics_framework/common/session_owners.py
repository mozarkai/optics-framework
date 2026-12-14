"""Which caller started each session, and how many sessions each caller runs, for ``optics serve`` and ``optics mcp``.

A caller is the name ``OPTICS_API_TOKENS`` gives a token, or None when no caller is named; with no named callers
every request is the same caller, so one limit covers the whole server. Owners live in one server process: a server
that takes up a session another server started, through a shared session store, adopts the caller stored with it.
"""
import os
import threading
from typing import Callable, Dict, Optional

from optics_framework.common.error import Code, OpticsError

ENV_MAX_SESSIONS = "OPTICS_MAX_SESSIONS_PER_CALLER"

_owners: Dict[str, Optional[str]] = {}
_starting: Dict[Optional[str], int] = {}
_lock = threading.Lock()


def max_sessions_per_caller() -> Optional[int]:
    """How many sessions each caller may run at once, from ``OPTICS_MAX_SESSIONS_PER_CALLER``; no limit by default."""
    raw = os.environ.get(ENV_MAX_SESSIONS, "").strip()
    if not raw:
        return None
    if not raw.isdigit() or int(raw) < 1:
        raise OpticsError(Code.E0501, f"{ENV_MAX_SESSIONS} must be a whole number from 1 up, not {raw!r}")
    return int(raw)


def reserve(caller: Optional[str], is_live: Callable[[str], bool], stop_with: str) -> Optional[str]:
    """Count a session the caller is starting; when the caller already runs its limit, count nothing and say why.

    ``is_live`` says whether a session still runs, so a session that ended without ``release`` frees its place here;
    ``stop_with`` names the way this server's caller ends one.
    """
    limit = max_sessions_per_caller()
    with _lock:
        for ended in [sid for sid in _owners if not is_live(sid)]:
            del _owners[ended]
        running = sum(1 for owner in _owners.values() if owner == caller) + _starting.get(caller, 0)
        if limit is not None and running >= limit:
            who = f"Caller '{caller}'" if caller else "This server"
            return f"{who} already runs {running} of the {limit} sessions {ENV_MAX_SESSIONS} allows; stop one with {stop_with} first"
        _starting[caller] = _starting.get(caller, 0) + 1
    return None


def settle(caller: Optional[str], session_id: Optional[str]) -> None:
    """Turn the caller's reservation into the session it started, or drop it when the start failed."""
    with _lock:
        _starting[caller] -= 1
        if session_id:
            _owners[session_id] = caller


def adopt(session_id: str, caller: Optional[str]) -> None:
    """Own a session for the caller that started it on another server; it was counted there, so no place is reserved."""
    with _lock:
        _owners[session_id] = caller


def release(session_id: str) -> None:
    """Free the place of a session that ended."""
    with _lock:
        _owners.pop(session_id, None)


def owner_of(session_id: str) -> Optional[str]:
    """The caller that started the session; None for a session no caller started, or without named callers."""
    with _lock:
        return _owners.get(session_id)
