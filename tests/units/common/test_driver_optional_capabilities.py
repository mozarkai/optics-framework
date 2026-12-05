import pytest

from optics_framework.common.driver_interface import DriverInterface
from optics_framework.common.error import Code, OpticsError


class _BareDriver(DriverInterface):
    pass


_BareDriver.__abstractmethods__ = frozenset()


def test_an_optional_capability_a_driver_lacks_raises_e0105():
    driver = _BareDriver()

    with pytest.raises(OpticsError) as excinfo:
        driver.go_back()

    assert excinfo.value.code == Code.E0105
    assert "'go_back' is not supported by the _BareDriver driver." in str(excinfo.value)


@pytest.mark.asyncio
async def test_remote_session_skips_artifacts_and_one_broken_finalizer_preserves_other_paths(tmp_path):
    from types import SimpleNamespace
    from optics_framework.common.session_manager import Session

    class RecordingDriver(_BareDriver):
        def start_run_artifacts(self, output_dir):
            assert output_dir == str(tmp_path)
            return lambda failed: [tmp_path / "trace.zip"] if failed else []

    session = SimpleNamespace(
        config=SimpleNamespace(execution_output_path=str(tmp_path), remote_caller=True),
        driver=SimpleNamespace(instances=[_BareDriver(), RecordingDriver()]),
    )
    callbacks = []
    await Session.start_run_artifacts(session, callbacks)
    assert callbacks == []
    session.config.remote_caller = False
    await Session.start_run_artifacts(session, callbacks)

    def broken(failed):
        raise OSError("could not save")

    assert await Session.finish_run_artifacts([broken, *callbacks], True) == [tmp_path / "trace.zip"]


def test_invalid_trace_setting_names_the_configuration_error():
    from optics_framework.engines.drivers.playwright import Playwright

    with pytest.raises(OpticsError, match="trace_on_failure") as excinfo:
        Playwright({"capabilities": {"trace_on_failure": "yes"}})
    assert excinfo.value.code == Code.E0501


def test_get_clipboard_text_raises_e0105_by_default():
    driver = _BareDriver()

    with pytest.raises(OpticsError) as excinfo:
        driver.get_clipboard_text()

    assert excinfo.value.code == Code.E0105
    assert "'get_clipboard_text' is not supported by the _BareDriver driver." in str(
        excinfo.value
    )


def test_set_clipboard_text_raises_e0105_by_default():
    driver = _BareDriver()

    with pytest.raises(OpticsError) as excinfo:
        driver.set_clipboard_text("paste-me")

    assert excinfo.value.code == Code.E0105
    assert "'set_clipboard_text' is not supported by the _BareDriver driver." in str(
        excinfo.value
    )


def test_set_network_raises_e0105_by_default():
    driver = _BareDriver()

    with pytest.raises(OpticsError) as excinfo:
        driver.set_network("offline")

    assert excinfo.value.code == Code.E0105
    assert not driver.supports("set_network")
