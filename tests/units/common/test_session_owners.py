import threading

import pytest

from optics_framework.common import session_owners

STOP = "the stop route"


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    monkeypatch.setattr(session_owners, "_owners", {})
    monkeypatch.setattr(session_owners, "_starting", {})
    monkeypatch.delenv(session_owners.ENV_MAX_SESSIONS, raising=False)


def _live(*ids):
    return lambda sid: sid in ids


def test_without_named_callers_the_limit_is_the_servers(monkeypatch):
    monkeypatch.setenv(session_owners.ENV_MAX_SESSIONS, "1")
    assert session_owners.reserve(None, _live(), STOP) is None
    assert session_owners.reserve(None, _live(), STOP).startswith("This server already runs 1 of the 1 sessions")


def test_without_a_limit_nobody_is_refused():
    for n in range(5):
        assert session_owners.reserve("alice", _live(), STOP) is None
        session_owners.settle("alice", f"s{n}")


def test_concurrent_starts_cannot_exceed_the_limit(monkeypatch):
    monkeypatch.setenv(session_owners.ENV_MAX_SESSIONS, "3")
    barrier = threading.Barrier(20)
    answers = []

    def start():
        barrier.wait()
        answers.append(session_owners.reserve("alice", _live(), STOP))

    threads = [threading.Thread(target=start) for _ in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert answers.count(None) == 3
