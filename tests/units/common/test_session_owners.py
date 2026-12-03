import threading

import pytest

from optics_framework.common import session_owners
from optics_framework.common.error import Code, OpticsError

STOP = "the stop route"


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    monkeypatch.setattr(session_owners, "_owners", {})
    monkeypatch.setattr(session_owners, "_starting", {})
    monkeypatch.delenv(session_owners.ENV_MAX_SESSIONS, raising=False)


def _live(*ids):
    return lambda sid: sid in ids


def test_a_caller_over_its_limit_is_refused_and_another_caller_is_counted_apart(monkeypatch):
    monkeypatch.setenv(session_owners.ENV_MAX_SESSIONS, "1")
    assert session_owners.reserve("alice", _live(), STOP) is None
    session_owners.settle("alice", "s1")

    refused = session_owners.reserve("alice", _live("s1"), STOP)
    assert refused == (f"Caller 'alice' already runs 1 of the 1 sessions {session_owners.ENV_MAX_SESSIONS} allows; "
                       f"stop one with {STOP} first")
    assert session_owners.reserve("bob", _live("s1"), STOP) is None


def test_without_named_callers_the_limit_is_the_servers(monkeypatch):
    monkeypatch.setenv(session_owners.ENV_MAX_SESSIONS, "1")
    assert session_owners.reserve(None, _live(), STOP) is None
    assert session_owners.reserve(None, _live(), STOP).startswith("This server already runs 1 of the 1 sessions")


def test_without_a_limit_nobody_is_refused():
    for n in range(5):
        assert session_owners.reserve("alice", _live(), STOP) is None
        session_owners.settle("alice", f"s{n}")


def test_a_start_that_fails_gives_its_place_back(monkeypatch):
    monkeypatch.setenv(session_owners.ENV_MAX_SESSIONS, "1")
    assert session_owners.reserve("alice", _live(), STOP) is None
    assert session_owners.reserve("alice", _live(), STOP) is not None
    session_owners.settle("alice", None)
    assert session_owners.reserve("alice", _live(), STOP) is None


@pytest.mark.parametrize("ending", ["release", "session gone"])
def test_an_ended_session_frees_its_place(monkeypatch, ending):
    monkeypatch.setenv(session_owners.ENV_MAX_SESSIONS, "1")
    session_owners.reserve("alice", _live(), STOP)
    session_owners.settle("alice", "s1")
    if ending == "release":
        session_owners.release("s1")
    assert session_owners.reserve("alice", _live("s1") if ending == "release" else _live(), STOP) is None
    assert session_owners.owner_of("s1") is None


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


@pytest.mark.parametrize("value", ["0", "-1", "two", "1.5"])
def test_a_bad_limit_is_refused(monkeypatch, value):
    monkeypatch.setenv(session_owners.ENV_MAX_SESSIONS, value)
    live = _live()
    with pytest.raises(OpticsError) as err:
        session_owners.reserve("alice", live, STOP)
    assert err.value.code == Code.E0501
