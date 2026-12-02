import tempfile
from pathlib import Path

import pytest

from optics_framework.common.config_handler import Config
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.session_manager import SessionManager
from optics_framework.common.utils import save_capture_text


def test_a_session_can_save_a_capture_in_a_new_configured_output_directory(tmp_path):
    output = tmp_path / "results" / "run-42"
    config = Config(execution_output_path=str(output))
    manager = SessionManager()
    session_id = manager.create_session(config, None, None, None, None)
    try:
        source = "<screen><button>Continue</button></screen>"
        assert save_capture_text(source, "screen", config.capture_dir) == "screen.xml"
        assert (output / "screen.xml").read_text(encoding="utf-8") == source
    finally:
        manager.terminate_session(session_id)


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


def test_an_invalid_output_path_rejects_the_session_and_cleans_up(tmp_path, monkeypatch):
    session_temp = tmp_path / "temp"
    session_temp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(session_temp))
    output = tmp_path / "results"
    output.write_text("existing file", encoding="utf-8")
    config = Config(execution_output_path=str(output), driver_sources=[{"nodriver": {"enabled": True}}])
    manager = SessionManager()

    with pytest.raises(OpticsError) as caught:
        manager.create_session(config, None, None, None, None)

    assert caught.value.code == Code.E0501
    assert str(output) in caught.value.message
    assert isinstance(caught.value.__cause__, FileExistsError)
    assert not manager.sessions
    assert list(session_temp.iterdir()) == []


def test_remote_session_captures_stay_in_its_temporary_output_directory(tmp_path, monkeypatch):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    requested = tmp_path / "caller-output"
    config = Config(remote_caller=True, execution_output_path=str(requested))
    manager = SessionManager()
    session_id = manager.create_session(config, None, None, None, None)
    try:
        assert save_capture_text("<screen/>", "screen", config.capture_dir) == "screen.xml"
        output = Path(config.execution_output_path)
        assert output != requested
        assert (output / "screen.xml").read_text(encoding="utf-8") == "<screen/>"
    finally:
        manager.terminate_session(session_id)

    assert list(tmp_path.iterdir()) == []
