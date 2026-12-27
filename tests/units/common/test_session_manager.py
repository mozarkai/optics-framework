import tempfile
import threading
import weakref
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from optics_framework.common.config_handler import Config
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.factories import DeviceFactory
from optics_framework.common.session_manager import SessionLimitReached, SessionManager


def _driver_config(name):
    return Config(driver_sources=[{name: {"enabled": True}}], save_captures=False)


def _start(manager, config, **kwargs):
    return manager.create_session(config, None, None, None, None, **kwargs)


def test_a_driver_place_is_held_while_opening_and_closing(monkeypatch):
    manager = SessionManager()
    manager.driver_limits = {"ble": 1}
    ble = _driver_config("ble")
    opening, closing, opened, closed = (threading.Event() for _ in range(4))
    build_calls = []

    def build(source, *_args, **_kwargs):
        name = next(iter(source))
        build_calls.append(name)
        if name != "ble":
            return SimpleNamespace(terminate=lambda: None)
        opening.set()
        if not opened.wait(5):
            raise TimeoutError("test did not let the driver open")

        def terminate():
            closing.set()
            if not closed.wait(5):
                raise TimeoutError("test did not let the driver close")

        return SimpleNamespace(terminate=terminate)

    monkeypatch.setattr(DeviceFactory, "create_instance_dynamic", build)
    try:
        with ThreadPoolExecutor() as threads:
            starting = threads.submit(_start, manager, ble)
            try:
                assert opening.wait(5)
                with pytest.raises(SessionLimitReached, match="ble"):
                    _start(manager, ble)
            finally:
                opened.set()
            session_id = starting.result(timeout=5)

            stopping = threads.submit(manager.terminate_session, session_id)
            try:
                assert closing.wait(5)
                with pytest.raises(SessionLimitReached, match="ble"):
                    _start(manager, ble)
                _start(manager, _driver_config("playwright"))
            finally:
                closed.set()
            stopping.result(timeout=5)

        # Stopping the old ID again must give back no additional place.
        _start(manager, ble)
        manager.terminate_session(session_id)
        with pytest.raises(SessionLimitReached, match="ble"):
            _start(manager, ble)
        assert build_calls == ["ble", "playwright", "ble"]
    finally:
        opened.set()
        closed.set()
        manager.terminate_all()


def test_a_group_takes_one_place_per_device_and_a_rejected_start_takes_none(monkeypatch):
    manager = SessionManager()
    manager.driver_limits = {"playwright": 2, "selenium": 1}
    entry = {"driver_sources": [{"playwright": {"enabled": True}}]}
    group = Config(devices={"first": entry, "second": entry}, save_captures=False)
    playwright = _driver_config("playwright")
    selenium = _driver_config("selenium")
    fallback = Config(driver_sources=[
        {"selenium": {"enabled": True}}, {"playwright": {"enabled": True}},
    ], save_captures=False)
    monkeypatch.setenv("OPTICS_DEVICE_IDLE_S", "0")
    monkeypatch.setattr(DeviceFactory, "create_instance_dynamic",
                        lambda *_args, **_kwargs: SimpleNamespace(terminate=lambda: None))
    try:
        first = _start(manager, playwright)
        with pytest.raises(SessionLimitReached, match="playwright"):
            _start(manager, group, devices=["first", "second"])
        manager.terminate_session(first)

        group_id = _start(manager, group, devices=["first", "second"])
        with pytest.raises(SessionLimitReached, match="playwright"):
            _start(manager, fallback)
        # The failed fallback request did not take the Selenium place.
        selenium_id = _start(manager, selenium)
        with pytest.raises(SessionLimitReached, match="playwright"):
            _start(manager, playwright)
        manager.terminate_session(selenium_id)
        manager.terminate_session(manager.get_session(group_id).devices["first"].session_id)

        both = _start(manager, fallback)
        with pytest.raises(SessionLimitReached, match="selenium"):
            _start(manager, selenium)
        manager.terminate_session(both)
        manager.terminate_session(group_id)
        _start(manager, group, devices=["first", "second"])
    finally:
        manager.terminate_all()


class _DriverBuildFailed(Exception):
    pass


def test_repeated_driver_entries_each_take_a_place(monkeypatch):
    manager = SessionManager()
    manager.driver_limits = {"playwright": 2}
    playwright = _driver_config("playwright")
    repeated = Config(driver_sources=playwright.driver_sources * 2, save_captures=False)
    built = []

    def build(source, *_args, **_kwargs):
        built.extend(source)
        return SimpleNamespace(terminate=lambda: None)

    monkeypatch.setattr(DeviceFactory, "create_instance_dynamic", build)
    try:
        first = _start(manager, playwright)
        with pytest.raises(SessionLimitReached, match="playwright"):
            _start(manager, repeated)
        assert built == ["playwright"]
        manager.terminate_session(first)

        both = _start(manager, repeated)
        with pytest.raises(SessionLimitReached, match="playwright"):
            _start(manager, playwright)
        assert built == ["playwright"] * 3
        manager.terminate_session(both)
        _start(manager, repeated)
    finally:
        manager.terminate_all()


def test_a_group_whose_idle_thread_cannot_start_closes_all_drivers(monkeypatch):
    manager = SessionManager()
    manager.driver_limits = {"playwright": 2}
    entry = {"driver_sources": [{"playwright": {"enabled": True}}]}
    group = Config(devices={"first": entry, "second": entry}, save_captures=False)
    stopped = []
    original_start = threading.Thread.start
    watcher_starts = []

    def start_thread(thread):
        if thread.name == "optics-idle-devices":
            watcher_starts.append(thread)
            if len(watcher_starts) == 2:
                raise RuntimeError("test could not start the second watcher")
        original_start(thread)

    def build(*_args, **_kwargs):
        return SimpleNamespace(terminate=lambda: stopped.append("closed"))

    monkeypatch.setenv("OPTICS_DEVICE_IDLE_S", "1")
    monkeypatch.setattr(threading.Thread, "start", start_thread)
    monkeypatch.setattr(DeviceFactory, "create_instance_dynamic", build)
    try:
        with pytest.raises(RuntimeError, match="test could not start the second watcher"):
            _start(manager, group, devices=["first", "second"])
        assert stopped == ["closed", "closed"]
        assert manager.in_use() == 0
        assert not watcher_starts[0].is_alive()
        _start(manager, group, devices=["first", "second"])
    finally:
        manager.terminate_all()


def test_a_failed_fallback_start_closes_drivers_before_returning_capacity(monkeypatch):
    manager = SessionManager()
    manager.driver_limits = {"ble": 1}
    ble = _driver_config("ble")
    config = Config(driver_sources=[
        {"ble": {"enabled": True}}, {"playwright": {"enabled": True}},
    ], save_captures=False)
    closing, closed = threading.Event(), threading.Event()

    def terminate():
        closing.set()
        if not closed.wait(5):
            raise TimeoutError("test did not let the driver close")

    def build(source, *_args, **_kwargs):
        if "playwright" in source:
            raise _DriverBuildFailed("could not build Playwright")
        return SimpleNamespace(terminate=terminate)

    monkeypatch.setattr(DeviceFactory, "create_instance_dynamic", build)
    try:
        with ThreadPoolExecutor() as threads:
            starting = threads.submit(_start, manager, config)
            try:
                assert closing.wait(5)
                with pytest.raises(SessionLimitReached, match="ble"):
                    _start(manager, ble)
            finally:
                closed.set()
            with pytest.raises(_DriverBuildFailed, match="could not build Playwright"):
                starting.result(timeout=5)
        _start(manager, ble)
    finally:
        manager.terminate_all()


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
