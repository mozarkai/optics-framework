import tempfile

import pytest

from optics_framework.common.config_handler import Config
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.session_manager import SessionManager
from optics_framework.engines.audio_sources import audio_input
from tests.units.fakes import SoundCard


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

    session_id = manager.create_session(Config(execution_output_path=output), None, None, None, None)
    manager.terminate_session(session_id)
    assert sorted(path.name for path in (tmp_path / "output").glob("junit_output*.xml")) == ["junit_output.xml"]


LOOPBACK = {"audio_input": {"enabled": True, "capabilities": {"device": "loopback"}}}


@pytest.mark.parametrize(("config", "code"), [
    pytest.param({"audio_sources": [LOOPBACK, {"audio_input": {"enabled": True, "capabilities": {"device": "Blue Yeti"}}}]},
                 Code.E0501, id="a second input that names no device"),
    pytest.param({"audio_sources": [LOOPBACK], "driver_sources": [{"nodriver": {"enabled": True}}]},
                 Code.E0601, id="a driver that does not exist"),
])
def test_a_session_that_cannot_start_stops_listening(tmp_path, monkeypatch, config, code):
    card = SoundCard()
    monkeypatch.setattr(audio_input, "sd", card)
    manager, session_config = SessionManager(), Config(execution_output_path=str(tmp_path), **config)
    with pytest.raises(OpticsError) as caught:
        manager.create_session(session_config, None, None, None, None)

    assert caught.value.code == code
    assert [stream.closed for stream in card.streams] == [True]
