import tempfile

import pytest

from optics_framework.common.config_handler import Config
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.session_manager import SessionManager, SessionLimitError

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

    session_id = manager.create_session(
        Config(execution_output_path=output),
        None,
        None,
        None,
        None,
        owner_id="caller_a",
    )

    session = manager.get_session(session_id)
    assert session is not None
    assert session.owner_id == "caller_a"

    manager.terminate_session(session_id)
    assert sorted(path.name for path in (tmp_path / "output").glob("junit_output*.xml")) == ["junit_output.xml"]




def test_global_session_limit_is_enforced(tmp_path, monkeypatch):
    monkeypatch.setenv("OPTICS_MAX_SESSIONS", "1")
    monkeypatch.delenv("OPTICS_MAX_SESSIONS_PER_CALLER", raising=False)

    manager = SessionManager()

    session_id = manager.create_session(
        Config(execution_output_path=str(tmp_path / "output")),
        None,
        None,
        None,
        None,
        owner_id="caller_a",
    )

    try:
        with pytest.raises(SessionLimitError):
            manager.create_session(
                Config(),
                None,
                None,
                None,
                None,
                owner_id="caller_b",
            )

        assert len(manager.sessions) == 1
    finally:
        manager.terminate_session(session_id)



def test_per_caller_session_limit_is_enforced(tmp_path, monkeypatch):
    monkeypatch.delenv("OPTICS_MAX_SESSIONS", raising=False)
    monkeypatch.setenv("OPTICS_MAX_SESSIONS_PER_CALLER", "1")

    manager = SessionManager()

    caller_a_session = manager.create_session(
        Config(execution_output_path=str(tmp_path / "caller_a")),
        None,
        None,
        None,
        None,
        owner_id="caller_a",
    )

    caller_b_session = None

    try:
        caller_b_session = manager.create_session(
            Config(execution_output_path=str(tmp_path / "caller_b")),
            None,
            None,
            None,
            None,
            owner_id="caller_b",
        )

        with pytest.raises(SessionLimitError):
            manager.create_session(
                Config(),
                None,
                None,
                None,
                None,
                owner_id="caller_a",
            )

        assert len(manager.sessions) == 2
    finally:
        manager.terminate_session(caller_a_session)
        if caller_b_session is not None:
            manager.terminate_session(caller_b_session)




def test_terminating_session_releases_quota(tmp_path, monkeypatch):
    monkeypatch.setenv("OPTICS_MAX_SESSIONS", "1")

    manager = SessionManager()

    first_session = manager.create_session(
        Config(execution_output_path=str(tmp_path / "first")),
        None, None, None, None,
        owner_id="caller_a",
    )

    manager.terminate_session(first_session)

    second_session = manager.create_session(
        Config(execution_output_path=str(tmp_path / "second")),
        None, None, None, None,
        owner_id="caller_b",
    )

    try:
        assert manager.get_session(second_session) is not None
    finally:
        manager.terminate_session(second_session)