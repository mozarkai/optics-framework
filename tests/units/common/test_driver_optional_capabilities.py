import pytest

from optics_framework.common.driver_interface import DriverInterface
from optics_framework.common.error import Code, OpticsError


class _BareDriver(DriverInterface):
    pass


_BareDriver.__abstractmethods__ = frozenset()


@pytest.mark.asyncio
async def test_remote_session_skips_artifacts_and_one_broken_finalizer_preserves_other_paths(tmp_path):
    from types import SimpleNamespace
    from optics_framework.common.session_manager import Session

    class RecordingDriver(_BareDriver):
        def start_run_artifacts(self, output_dir):
            assert output_dir == str(tmp_path)
            return lambda failed: [tmp_path / "trace.zip"] if failed else []

    class FailingDriver(_BareDriver):
        def start_run_artifacts(self, output_dir):
            raise OSError("could not start")

    from optics_framework.common.idle_devices import IdleDevices

    session = object.__new__(Session)
    session.devices = {}
    session.device = None
    session.group = session
    session.idle = IdleDevices()
    session.config = SimpleNamespace(execution_output_path=str(tmp_path), remote_caller=True)
    session.driver = SimpleNamespace(instances=[FailingDriver(), _BareDriver(), RecordingDriver()])
    callbacks = []
    await session.start_run_artifacts(callbacks)
    session.start_run_artifacts_sync(callbacks)
    assert callbacks == []
    session.config.remote_caller = False
    await session.start_run_artifacts(callbacks)

    def broken(failed):
        raise OSError("could not save")

    assert await Session.finish_run_artifacts([broken, *callbacks], True) == [tmp_path / "trace.zip"]
    callbacks.clear()
    session.start_run_artifacts_sync(callbacks)
    assert Session.finish_run_artifacts_sync([broken, *callbacks], True) == [tmp_path / "trace.zip"]

    group = object.__new__(Session)
    group.group = group
    group.idle = IdleDevices()
    group.device = None
    group.devices = {}
    for name in ("a", "b"):
        part = object.__new__(Session)
        part.group, part.device, part.devices = group, name, {}
        part.config = session.config
        part.driver = SimpleNamespace(instances=[RecordingDriver()])
        group.devices[name] = part
    callbacks.clear()
    group.start_run_artifacts_sync(callbacks)
    assert len(callbacks) == 2


def test_invalid_trace_setting_names_the_configuration_error():
    from optics_framework.engines.drivers.playwright import Playwright

    with pytest.raises(OpticsError, match="trace_on_failure") as excinfo:
        Playwright({"capabilities": {"trace_on_failure": "yes"}})
    assert excinfo.value.code == Code.E0501
