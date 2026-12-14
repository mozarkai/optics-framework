import tempfile
import weakref
from types import SimpleNamespace

import pytest

from optics_framework.common.config_handler import Config
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.session_manager import SessionManager
from optics_framework.common.session_store import SessionStore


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


class _ServerHeldDriver:
    """A driver whose server keeps its session, so another process can take the session up."""

    supports_session_migration = True

    def __init__(self) -> None:
        self.calls: list[str] = []

    def detach(self) -> None:
        self.calls.append("detach")

    def terminate(self) -> None:
        self.calls.append("terminate")


@pytest.mark.parametrize(("shared", "shutdown", "driver_call"), [
    (False, False, "terminate"),
    (False, True, "terminate"),
    (True, False, "terminate"),
    # A server that shares its sessions leaves one that can move running for the server that takes it up.
    (True, True, "detach"),
], ids=["stopped", "server stops", "stopped, shared", "server stops, shared"])
def test_a_session_that_ends_here_frees_its_engines_while_a_caller_still_holds_them(tmp_path, shared, shutdown, driver_call):
    manager = SessionManager()
    if shared:
        manager.share(SessionStore(str(tmp_path / "sessions.db")), lambda *_: pytest.fail("nothing is rebuilt"))
    config = Config(image_detection=[{"templatematch": {"enabled": True}}], execution_output_path=str(tmp_path))
    session_id = manager.create_session(config, None, None, None, None, recipe={})
    session = manager.get_session(session_id)
    held = session.optics.get_image_detection()
    engine = weakref.ref(held.instances[0])
    driver = _ServerHeldDriver()
    session.driver = SimpleNamespace(instances=[driver])
    del session

    if shutdown:
        manager.terminate_all()
    else:
        manager.terminate_session(session_id)

    assert engine() is None
    assert driver.calls == [driver_call]
    assert manager.get_session(session_id) is None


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
