import json
import multiprocessing
import os
import signal
import re
import sqlite3
import tempfile
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace
from uuid import uuid4
import weakref

import pytest

from optics_framework.common import session_store
from optics_framework.common.config_handler import Config
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.session_manager import SessionManager
from optics_framework.common.session_transfer import MoveSession, TransferError


def test_a_session_that_cannot_start_leaves_nothing_behind(tmp_path, monkeypatch):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "temp"))
    (tmp_path / "temp").mkdir()
    output = str(tmp_path / "output")
    manager = SessionManager()
    config = Config(driver_sources=[{"nodriver": {"enabled": True}}], execution_output_path=output)
    with pytest.raises(OpticsError) as caught:
        manager.create_session(config, None, None, None, None)
    assert caught.value.code == Code.E0601
    assert list((tmp_path / "temp").iterdir()) == []

    # dry_run (open_devices=False) also refuses an unknown driver name with E0601.
    with pytest.raises(OpticsError) as dry_caught:
        manager.create_session(config, None, None, None, None, open_devices=False)
    assert dry_caught.value.code == Code.E0601

    session_id = manager.create_session(Config(execution_output_path=output), None, None, None, None)
    manager.terminate_session(session_id)
    assert sorted(path.name for path in (tmp_path / "output").glob("junit_output*.xml")) == ["junit_output.xml"]


def test_an_older_store_keeps_its_events_and_releases_expired_holders(monkeypatch, tmp_path):
    sid, destination = str(uuid4()), uuid4()
    path = tmp_path / "sessions.db "
    endpoint = "http://user:password@grid.test:4444"
    state = {"variables": {}, "secrets": [], "modules": None, "apis": None, "popup_rules": [], "templates": {},
             "driver": {"name": "selenium", "params": {"reattach_handle": "browser"}, "endpoint": endpoint},
             "pinned_to": None, "pending_events": [{"message": "old"}]}
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, recipe TEXT, state TEXT, version INTEGER, owner TEXT, lease_until REAL)")
        db.execute("INSERT INTO sessions VALUES (?, '{}', ?, 1, NULL, 0)", (sid, json.dumps(state)))
    now = 100.0
    monkeypatch.setattr(session_store, "time", SimpleNamespace(time=lambda: now))
    monkeypatch.setenv(session_store.ENV_SESSION_LEASE_S, "30")
    monkeypatch.setenv(session_store.ENV_TRANSFER_KEY, "migration-test-key")
    monkeypatch.setenv(session_store.ENV_SESSION_STORE, str(path))
    monkeypatch.setattr(session_store, "MAX_PENDING_EVENTS", 3)
    store = session_store.store_from_env()
    assert store.belongs_to(sid, None)
    assert not store.belongs_to(sid, "alice")
    snap = store.export(sid)
    assert snap.state.pending_events == [{"message": "old"}]
    assert re.fullmatch(r"hmac-sha256:[0-9a-f]{64}", snap.state.driver.endpoint)
    assert store.take(sid, "command")[0] is session_store.Take.TAKEN
    store.open_stream(sid, "subscriber")
    assert store.reserve_event(sid, "subscriber") == {"message": "old"}
    store.open_stream(sid, "second")
    assert store.reserve_event(sid, "second") is None
    store.close_stream("subscriber")
    assert store.reserve_event(sid, "second") == {"message": "old"}
    store.acknowledge_event(sid, "second")
    assert store.reserve_event(sid, "second") is None
    for number in range(5):
        store.append_event(sid, "command", {"number": number})
    store.give_back(sid, "command", None)
    with pytest.raises(TransferError, match="request or stream"):
        store.export(sid)
    store.take(sid, "command")
    assert store.reserve_event(sid, "second") == {"number": 2}
    now += store.lease_s + 1
    snap = store.export(sid)
    assert snap.state.pending_events == [{"number": 2}, {"number": 3}, {"number": 4}]
    assert not store.renew(sid, "command")
    assert not store.renew_stream("second")
    move = MoveSession(destination=destination, digest=snap.digest())
    ticket = store.depart(sid, move)
    assert store.depart(sid, move) == ticket
    assert not store.exists(sid)


def test_two_workers_share_start_capacity_and_an_expired_start_cannot_take_it_back(tmp_path, monkeypatch):
    a, b = (session_store.SessionStore(str(tmp_path / "sessions.db"), lease_s=30) for _ in range(2))
    now = 100.0
    monkeypatch.setattr(session_store, "time", SimpleNamespace(time=lambda: now))
    both = Barrier(2)

    def reserve(store, token):
        both.wait(timeout=5)
        try:
            store.reserve_start(token, "alice", 1)
        except TransferError as exc:
            return exc.status
        return token

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(reserve, [a, b], ["first", "second"]))
    assert results.count(429) == 1
    [winner] = [token for token in results if isinstance(token, str)]
    now += 20
    assert b.renew_start(winner)
    now += 20
    with pytest.raises(TransferError, match="already runs 1"):
        a.reserve_start("retry", "alice", 1)
    now += 11
    b.reserve_start("retry", "alice", 1)
    assert not a.renew_start(winner)
    recipe = {"rest_caller": "alice"}
    with pytest.raises(TransferError, match="expired"):
        a.add("late", recipe, {}, start_slot=winner)
    b.add("active", recipe, {}, start_slot="retry")
    assert not a.exists("late")
    assert a.belongs_to("active", "alice")
    with pytest.raises(TransferError, match="already runs 1"):
        a.reserve_start("next", "alice", 1)
    a.reserve_start("independent", "bob", 1)


def _worker_at_driver_dispatch(path, sid, pipe):
    from optics_framework.engines.drivers._webdriver_session import open_webdriver

    class Transport:
        def execute(self, command):
            pipe.send(("dispatch", command))
            pipe.recv()
            return command

    store = session_store.SessionStore(path)
    manager = SessionManager()
    manager.share(store, lambda recipe: None)
    store.take(sid, manager.server_id)
    with manager.driver_commands(sid):
        client = open_webdriver(Transport)
        pipe.send(client.execute("first"))
        pipe.recv()
        try:
            client.execute("late")
        except OpticsError as exc:
            pipe.send(exc.code)


@pytest.mark.parametrize("finish", ["resume", "kill"])
def test_a_dispatch_fences_only_its_session_until_the_worker_returns_or_dies(tmp_path, monkeypatch, finish):
    pytest.importorskip("selenium")
    sid, other = str(uuid4()), str(uuid4())
    path = str(tmp_path / "sessions.db")
    store = session_store.SessionStore(path)
    store.add(sid, {}, {})
    store.add(other, {}, {})
    ctx = multiprocessing.get_context("spawn")
    parent, child = ctx.Pipe()
    worker = ctx.Process(target=_worker_at_driver_dispatch, args=(path, sid, child))
    worker.start()
    child.close()
    try:
        assert parent.poll(30)
        assert parent.recv() == ("dispatch", "first")
        if hasattr(signal, "SIGSTOP"):
            os.kill(worker.pid, signal.SIGSTOP)
        _, held = store.take(sid, "replacement")
        monkeypatch.setattr(session_store, "time", SimpleNamespace(time=lambda: held.lease_until + 1))
        assert store.take(sid, "replacement")[0] is session_store.Take.HELD
        move = MoveSession(destination=uuid4(), digest="0" * 64)
        with pytest.raises(TransferError, match="request or stream"):
            store.depart(sid, move)
        assert store.take(other, "replacement")[0] is session_store.Take.TAKEN
        with store.dispatch(other, "replacement"):
            store.require_owner(other, "replacement")

        if finish == "kill":
            worker.kill()
            worker.join(10)
            assert not worker.is_alive()
        else:
            if hasattr(signal, "SIGCONT"):
                os.kill(worker.pid, signal.SIGCONT)
            parent.send("finish")
            assert parent.poll(10)
            assert parent.recv() == "first"
        assert store.take(sid, "replacement")[0] is session_store.Take.TAKEN
        if finish == "resume":
            parent.send("next")
            assert parent.poll(10)
            assert parent.recv() == Code.E0109
        assert store.remove(sid, "replacement", None, None)
    finally:
        if worker.is_alive():
            worker.kill()
        worker.join(10)
        parent.close()


def test_a_terminated_session_frees_its_engines_while_a_caller_still_holds_them(tmp_path):
    manager = SessionManager()
    config = Config(image_detection=[{"templatematch": {"enabled": True}}], execution_output_path=str(tmp_path))
    session_id = manager.create_session(config, None, None, None, None)
    held = manager.get_session(session_id).optics.get_image_detection()
    engine = weakref.ref(held.instances[0])

    manager.terminate_session(session_id)

    assert engine() is None


@pytest.mark.parametrize("driver_fails", [False, True])
def test_terminating_session_delivers_pending_events_once(monkeypatch, driver_fails):
    manager = SessionManager()
    session_id = manager.create_session(Config(), None, None, None, None)
    session = manager.get_session(session_id)
    assert session is not None

    def terminate_driver():
        session.event_sdk.all_events.append({"eventName": "Driver closed"})
        if driver_fails:
            raise RuntimeError("driver lost its connection")

    session.driver = SimpleNamespace(terminate=terminate_driver)
    delivered = []

    def send_batch(events):
        delivered.extend(events)
        return True

    monkeypatch.setattr(session.event_sdk, "send_batch_events", send_batch)
    session.event_sdk.all_events.append({"eventName": "Step completed"})

    manager.terminate_session(session_id)
    manager.terminate_session(session_id)

    assert delivered == [{"eventName": "Step completed"}, {"eventName": "Driver closed"}]
    assert manager.get_session(session_id) is None
