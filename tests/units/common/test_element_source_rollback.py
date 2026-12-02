"""Real camera sockets must not outlive a source batch that never reached its session."""
import socket
from contextlib import ExitStack

import pytest

from optics_framework.common.base_factory import GenericFactory
from optics_framework.common.config_handler import Config
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.factories import DeviceFactory
from optics_framework.common.instance_fallback import InstanceFallback
from optics_framework.common.session_manager import SessionManager
from optics_framework.engines.elementsources.camera_screenshot import CameraScreenshot
from tests.units.fakes import Phone, PhoneDriver


@pytest.fixture(autouse=True)
def core_driver(monkeypatch):
    """Only the camera needs real I/O; session construction must not require a browser extra."""
    driver = PhoneDriver(Phone([]))
    monkeypatch.setattr(driver, "terminate", lambda: None)
    monkeypatch.setattr(DeviceFactory, "get_driver", lambda *args, **kwargs: InstanceFallback([driver]))


def test_failed_source_batch_does_not_leave_camera_connection_after_session_teardown(monkeypatch):
    monkeypatch.setattr(GenericFactory._registry, "instances", {})
    manager = SessionManager()
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.settimeout(2)
        config = Config(save_captures=False,
                        driver_sources=[{"test_phone": {"enabled": True}}],
                        elements_sources=[
                            {"camera_screenshot": {"enabled": True, "capabilities": {"url": f"127.0.0.1:{listener.getsockname()[1]}"}}},
                            {"missing_element_source_probe": {"enabled": True}},
                        ])
        sid = manager.create_session(config, None, None, None, None)
        try:
            optics = manager.get_session(sid).optics
            with pytest.raises(OpticsError) as failure:
                optics.get_element_source()
            assert failure.value.code == Code.E0601
            with listener.accept()[0] as connection:
                connection.settimeout(0.2)
                manager.terminate_session(sid)
                try:
                    received = connection.recv(1)
                except TimeoutError:
                    received = b"connection still open"
                assert received == b"", "session teardown leaked the first source's live TCP connection"
                assert "camera_screenshot" not in GenericFactory._registry.instances
        finally:
            manager.terminate_all()
            camera = GenericFactory._registry.instances.get("camera_screenshot")
            if camera is not None:
                camera.close()


@pytest.mark.parametrize("close_fails", [False, True])
def test_source_rollback_closes_every_owned_connection_and_preserves_the_startup_error(monkeypatch, close_fails):
    monkeypatch.setattr(GenericFactory._registry, "instances", {})
    created, closed, failed = [], [], set()
    original_init, original_close = CameraScreenshot.__init__, CameraScreenshot.close

    def opened(self, config=None, driver=None):
        original_init(self, config=config, driver=driver)
        created.append(self)

    def close(self):
        original_close(self)
        if self not in created:
            return
        closed.append(self.port)
        if close_fails and self is created[-1] and id(self) not in failed:
            failed.add(id(self))
            raise OSError("injected cleanup failure")

    monkeypatch.setattr(CameraScreenshot, "__init__", opened)
    monkeypatch.setattr(CameraScreenshot, "close", close)
    manager = SessionManager()
    with ExitStack() as stack:
        listeners = [stack.enter_context(socket.socket()) for _ in range(2)]
        for listener in listeners:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            listener.settimeout(2)
        ports = [listener.getsockname()[1] for listener in listeners]
        sources = [{"camera_screenshot": {"enabled": True, "capabilities": {"url": f"127.0.0.1:{port}"}}} for port in ports]
        sources.append({"missing_element_source_probe": {"enabled": True}})
        sid = manager.create_session(Config(save_captures=False,
                                           driver_sources=[{"test_phone": {"enabled": True}}],
                                           elements_sources=sources), None, None, None, None)
        try:
            optics = manager.get_session(sid).optics
            with pytest.raises(OpticsError) as failure:
                optics.get_element_source()
            assert failure.value.code == Code.E0601
            assert "missing_element_source_probe" in str(failure.value)
            assert closed == ports[::-1]
            for listener in listeners:
                connection = stack.enter_context(listener.accept()[0])
                connection.settimeout(0.2)
                assert connection.recv(1) == b""
            assert "camera_screenshot" not in GenericFactory._registry.instances
        finally:
            manager.terminate_all()
            for camera in created:
                original_close(camera)
